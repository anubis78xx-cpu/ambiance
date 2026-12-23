"""Native audio engine: ffmpeg decodes, PortAudio/WASAPI plays.

Exclusive mode (default): the device is opened at the file's own sample rate and bit depth, so the samples
reach the DAC untouched (bit-perfect) when the volume is at 100%. When the device cannot take that rate,
ffmpeg resamples with a long high-precision filter to the closest rate it accepts (same family first:
44.1k -> 88.2k/176.4k, 48k -> 96k/192k). Shared mode plays float32 at the Windows mix rate, resampled by
ffmpeg rather than by Windows.

Gapless: the next track is decoded into the same buffer when its output format matches.
Volume below 100% is applied in 64-bit float with TPDF dither.
"""
import collections
import os
import subprocess
import threading
import time

import numpy as np
import sounddevice as sd

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
BUFFER_SECONDS = 2.0
RESAMPLE = "filter_size=256:phase_shift=12:cutoff=0.97:linear_interp=1"
FAMILIES = {44100: (44100, 88200, 176400, 352800), 48000: (48000, 96000, 192000, 384000)}
DTYPES = {"int16": ("s16le", 2), "int24": ("s32le", 3), "int32": ("s32le", 4), "float32": ("f32le", 4)}
VOICE_DUCK = 0.25                    # music level while a voice talks over it
FULL = {"int16": 32767.0, "int24": 8388607.0, "int32": 2147483647.0, "float32": 1.0}


class Pcm:
    """Byte FIFO shared by the decoder thread and the audio callback."""

    def __init__(self):
        self.q = collections.deque()
        self.n = 0
        self.lock = threading.Lock()
        self.room = threading.Condition(self.lock)

    def put(self, b, limit, stop):
        with self.room:
            while self.n > limit and not stop.is_set():
                self.room.wait(0.1)
            if stop.is_set():
                return
            self.q.append(b)
            self.n += len(b)

    def get(self, want, fb):
        with self.lock:
            want = min(want, self.n - self.n % fb)
            out = bytearray()
            while len(out) < want:
                b = self.q[0]
                need = want - len(out)
                if len(b) <= need:
                    out += b
                    self.q.popleft()
                else:
                    out += b[:need]
                    self.q[0] = b[need:]
            self.n -= want
            self.room.notify_all()
            return bytes(out)

    def clear(self):
        with self.lock:
            self.q.clear()
            self.n = 0
            self.room.notify_all()


def wasapi():
    for i, h in enumerate(sd.query_hostapis()):
        if "WASAPI" in h["name"]:
            return i, h
    return None, None


def devices():
    _, h = wasapi()
    if not h:
        return []
    out = []
    for i in h["devices"]:
        d = sd.query_devices(i)
        if d["max_output_channels"] > 0:
            out.append({"id": i, "name": d["name"], "default": i == h["default_output_device"],
                        "sr": int(d["default_samplerate"]), "ch": d["max_output_channels"]})
    return out


OUT_LATENCY = 0.25
BOOST = {"mmcss": False}


def boost_audio_thread():
    """The thread that feeds the sound card gets Windows' "Pro Audio" scheduling (MMCSS) and a time-critical
    priority, like music players do: moving windows or a busy screen no longer delays it into a gap."""
    try:
        import ctypes
        from ctypes import wintypes
        task = wintypes.DWORD(0)
        avrt = ctypes.WinDLL("avrt")
        avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
        h = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(task))
        if h:
            avrt.AvSetMmThreadPriority(wintypes.HANDLE(h), 2)
        BOOST["mmcss"] = bool(h)   # AVRT_PRIORITY_HIGH
        k = ctypes.windll.kernel32
        k.GetCurrentThread.restype = ctypes.c_void_p             # 64-bit handle, never cut to an int
        k.SetThreadPriority(ctypes.c_void_p(k.GetCurrentThread()), 15)   # THREAD_PRIORITY_TIME_CRITICAL
    except Exception:
        pass


class Engine:
    def __init__(self, ffmpeg):
        self.ffmpeg = ffmpeg
        self.device = None            # None = Windows default output
        self.exclusive = True
        self._tls = threading.local()
        self.underruns = 0
        self.gain = 1.0               # player volume (slider)
        self.win_gain = 1.0           # Windows volume of the output, applied by us in exclusive mode
        self.win_db = 0.0
        self.win_mute = False
        self._g_last = 1.0
        threading.Thread(target=self._winvol_loop, daemon=True).start()
        self.lock = threading.RLock()
        self.pcm = Pcm()
        self.stream = None
        self.cfg = None               # output config of the stream / decoder
        self.proc = None
        self.dec_thread = None
        self.dec_stop = threading.Event()
        self.segments = []            # [start_frame, track_id, offset_seconds, duration]
        self.played = 0               # frames sent to the device since the buffer was (re)started
        self.written = 0              # frames decoded into the buffer
        self.playing = False
        self.eof = False              # decoder finished and nothing queued
        self.ended_gen = 0
        self.gen = 0
        self.error = ""
        self.next_track = None        # (track_id, path, info) for gapless
        self.viz = np.zeros(16384, dtype=np.float32)
        self.viz_pos = 0
        self.spec = None
        self.last_out_time = 0.0
        # A voice talking over the music: the music goes down (duck) and the voice is mixed in, so it comes
        # out of the same speakers even in exclusive mode, where no other app can play
        self.duck = 1.0               # music level asked from outside (1 = normal)
        self.voice = None             # float32 mono at the output rate, or None
        self.voice_pos = 0
        self.voice_done = threading.Event()

    # ---------------------------------------------------------------- format decisions
    def _device_index(self):
        if self.device is not None:
            return self.device
        _, h = wasapi()
        return h["default_output_device"] if h else None

    def _try(self, dev, sr, ch, dtype):
        extra = sd.WasapiSettings(exclusive=self.exclusive)
        try:
            sd.check_output_settings(device=dev, channels=ch, dtype=dtype, samplerate=sr, extra_settings=extra)
            return True
        except Exception:
            return False

    def plan(self, info):
        """Output config for a track: what the device will receive."""
        dev = self._device_index()
        d = sd.query_devices(dev)
        src_sr = int(info.get("sr") or 44100)
        bits = int(info.get("bits") or 0)
        dsd = info.get("codec") == "DSD"
        if dsd:
            src_sr = 352800 if src_sr >= 2822400 else src_sr
        ch = max(1, min(int(info.get("ch") or 2), d["max_output_channels"], 8))
        if ch == 1:
            ch = 2 if d["max_output_channels"] >= 2 else 1   # mono sent as identical L/R, still bit-exact
        if not self.exclusive:
            sr = int(d["default_samplerate"])
            return {"dev": dev, "sr": sr, "ch": min(ch, 2) if ch > d["max_output_channels"] else ch,
                    "dtype": "float32", "src_sr": src_sr, "resample": sr != src_sr, "dsd": dsd,
                    "upmono": info.get("ch") == 1, "exclusive": False, "src_bits": bits}
        lossy = not info.get("lossless")
        if bits and bits <= 16 and not dsd and not lossy:
            order = ["int16", "int32", "int24"]
        else:
            order = ["int32", "int24", "int16"]
        fam = 44100 if src_sr % 11025 == 0 else 48000
        rates = [src_sr] if not dsd else []
        rates += sorted([r for r in FAMILIES[fam] if r != src_sr], key=lambda r: (r < min(src_sr, 192000), abs(r - src_sr)))
        rates += [r for r in FAMILIES[48000 if fam == 44100 else 44100]]
        for sr in rates:
            for dt in order:
                if self._try(dev, sr, ch, dt):
                    return {"dev": dev, "sr": sr, "ch": ch, "dtype": dt, "src_sr": src_sr, "resample": sr != src_sr,
                            "dsd": dsd, "upmono": info.get("ch") == 1, "exclusive": True, "src_bits": bits}
        self.exclusive_failed = True
        sr = int(d["default_samplerate"])
        return {"dev": dev, "sr": sr, "ch": min(ch, 2), "dtype": "float32", "src_sr": src_sr, "resample": sr != src_sr,
                "dsd": dsd, "upmono": info.get("ch") == 1, "exclusive": False, "src_bits": bits}

    @staticmethod
    def same(a, b):
        return a and b and all(a[k] == b[k] for k in ("dev", "sr", "ch", "dtype", "exclusive"))

    # ---------------------------------------------------------------- decoding
    def _cmd(self, path, cfg, seek):
        fmt = DTYPES[cfg["dtype"]][0]
        cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
        if seek > 0:
            cmd += ["-ss", f"{seek:.3f}"]
        cmd += ["-i", path, "-map", "0:a:0", "-vn"]
        filters = []
        if cfg["dsd"]:
            filters.append(f"aresample={cfg['sr']}:{RESAMPLE}:dither_method=triangular_hp")
            filters.append("lowpass=f=50000:poles=2" if cfg["sr"] > 100000 else "lowpass=f=24000:poles=2")
        elif cfg["resample"]:
            dith = ":dither_method=triangular_hp" if cfg["dtype"] == "int16" else ""
            filters.append(f"aresample={cfg['sr']}:{RESAMPLE}{dith}")
        if filters:
            cmd += ["-af", ",".join(filters)]
        cmd += ["-ac", str(cfg["ch"]), "-ar", str(cfg["sr"]), "-f", fmt, "-acodec", "pcm_" + fmt, "pipe:1"]
        return cmd

    def _decode(self, path, cfg, seek, stop):
        fb = cfg["ch"] * DTYPES[cfg["dtype"]][1]
        limit = int(BUFFER_SECONDS * cfg["sr"] * fb)
        while True:
            proc = subprocess.Popen(self._cmd(path, cfg, seek), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    creationflags=NO_WINDOW)
            self.proc = proc
            rest = b""
            total = 0
            while not stop.is_set():
                b = proc.stdout.read(65536)
                if not b:
                    break
                if cfg["dtype"] == "int24":           # s32 -> packed 24 bit (drop the low byte, which is 0)
                    b = rest + b
                    cut = len(b) - len(b) % 4
                    b, rest = b[:cut], b[cut:]
                    b = np.frombuffer(b, dtype=np.uint8).reshape(-1, 4)[:, 1:].tobytes()
                total += len(b)
                self.pcm.put(b, limit, stop)
                if stop.is_set():
                    break
                self.written += len(b) // fb
            proc.stdout.close()
            err = proc.stderr.read().decode("utf-8", "replace")[-300:]
            proc.wait()
            if stop.is_set():
                return
            if total == 0 and err:
                with self.lock:
                    self.error = err.strip() or "lecture impossible"
            # gapless: chain the next track when it fits the same output
            with self.lock:
                if stop.is_set():
                    return
                nxt = self.next_track
                self.next_track = None
                ncfg = self.plan(nxt[2]) if nxt else None
                if nxt and self.same(ncfg, cfg):
                    self.segments.append([self.written, nxt[0], 0.0, float(nxt[2].get("dur") or 0)])
                    path, seek = nxt[1], 0
                    continue
                self.pending_next = nxt
                self.eof = True
            return

    def _stop_decoder(self):
        self.dec_stop.set()
        p = self.proc
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass
        self.dec_stop = threading.Event()
        self.pcm.clear()

    # ---------------------------------------------------------------- output
    def _callback(self, out, frames, t, status):
        if not getattr(self._tls, "boosted", False):
            self._tls.boosted = True
            boost_audio_thread()
        if status.output_underflow:
            self.underruns += 1      # a gap in the sound: the card got nothing in time
        cfg = self.cfg
        fb = cfg["ch"] * DTYPES[cfg["dtype"]][1]
        need = frames * fb
        data = self.pcm.get(need, fb)
        n = len(data)
        if n:
            dt = cfg["dtype"]
            if dt == "int24":
                raw = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3)
                x = (raw[:, 0].astype(np.int32) | (raw[:, 1].astype(np.int32) << 8) | (raw[:, 2].astype(np.int8).astype(np.int32) << 16))
            else:
                x = np.frombuffer(data, dtype=dt)
            src = x
            voice = self.voice
            duck = self.duck if voice is None else min(self.duck, VOICE_DUCK)
            g = self.gain * (self.win_gain if cfg["exclusive"] else 1.0) * duck
            g0, self._g_last = self._g_last, g
            if g != 1.0 or g0 != 1.0 or voice is not None:
                full = FULL[dt]
                if g0 != g:      # ramp over the block: no click when the volume moves
                    ramp = np.linspace(g0, g, len(x) // cfg["ch"], endpoint=False).repeat(cfg["ch"])
                    y = x.astype(np.float64) * ramp
                else:
                    y = x.astype(np.float64) * g
                if voice is not None:
                    k = len(x) // cfg["ch"]
                    seg = voice[self.voice_pos:self.voice_pos + k]
                    self.voice_pos += k
                    if len(seg):
                        vv = np.zeros(k)
                        vv[:len(seg)] = seg
                        y += np.repeat(vv, cfg["ch"]) * (full * (self.win_gain if cfg["exclusive"] else 1.0))
                    if self.voice_pos >= len(voice):
                        self.voice = None
                        self.voice_done.set()
                    if dt == "float32":
                        y = np.clip(y, -1.0, 1.0)
                if dt != "float32":
                    y += (np.random.random_sample(y.shape) - np.random.random_sample(y.shape))
                    y = np.clip(np.rint(y), -full - 1, full)
                if dt == "int24":
                    yi = y.astype(np.int32)
                    data = np.stack([(yi & 255), (yi >> 8) & 255, (yi >> 16) & 255], axis=1).astype(np.uint8).tobytes()
                else:
                    data = y.astype(dt).tobytes()
            x = src              # the visualiser follows the music, not the volume
            # mono mix for the visualiser
            m = (np.asarray(x, dtype=np.float32).reshape(-1, cfg["ch"]).mean(axis=1) / FULL[dt]) if dt != "float32" \
                else np.asarray(x, dtype=np.float32).reshape(-1, cfg["ch"]).mean(axis=1)
            k = len(m)
            if k >= len(self.viz):
                self.viz[:] = m[-len(self.viz):]
            else:
                self.viz = np.roll(self.viz, -k)
                self.viz[-k:] = m
            out[:n] = data
        if n < need:
            out[n:] = b"\x00" * (need - n)
        # no lock here: stream.abort() is called under self.lock and waits for this callback
        self.played += n // fb
        if n < need and self.eof and self.pcm.n < fb:
            self.ended_gen = self.gen
            self.playing = False
            raise sd.CallbackStop()

    def _open(self):
        """A quarter of a second of buffer at the output: moving a window or a busy screen can delay
        the callback for a moment without a gap in the sound (2026-12-19). "high" if the device refuses."""
        cfg = self.cfg
        extra = sd.WasapiSettings(exclusive=cfg["exclusive"])
        last = None
        for latency in (OUT_LATENCY, "high"):
            try:
                self.stream = sd.RawOutputStream(samplerate=cfg["sr"], channels=cfg["ch"], dtype=cfg["dtype"],
                                                 device=cfg["dev"], extra_settings=extra, latency=latency,
                                                 callback=self._callback, finished_callback=self._finished)
                self.stream.start()
                return
            except Exception as e:  # noqa: BLE001
                last = e
                self.stream = None
        raise last

    def _finished(self):
        pass

    def _close(self):
        s, self.stream = self.stream, None
        if s:
            try:
                s.abort()
                s.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- commands
    def load(self, tid, path, info, seek=0.0, autoplay=True):
        with self.lock:
            self._stop_decoder()
            self.gen += 1
            self.error = ""
            self.eof = False
            self.next_track = None
            self.pending_next = None
            cfg = self.plan(info)
            if not self.same(cfg, self.cfg):
                self._close()
            self.cfg = cfg
            self.played = 0
            self.written = 0
            self.segments = [[0, tid, float(seek), float(info.get("dur") or 0)]]
            self.dec_thread = threading.Thread(target=self._decode, args=(path, cfg, seek, self.dec_stop), daemon=True)
            self.dec_thread.start()
            if autoplay:
                self.play()
            return self.status()

    def queue(self, tid, path, info):
        with self.lock:
            self.next_track = (tid, path, info) if tid else None

    def play(self):
        with self.lock:
            if not self.cfg:
                return self.status()
            if self.stream is None or not self.stream.active:
                self._close()
                try:
                    self._open()
                except Exception as e:
                    if self.cfg["exclusive"]:       # device busy or refused: fall back to shared mode
                        self.error = ""
                        self.cfg = dict(self.cfg)
                        self.exclusive_busy = str(e)
                        return self._fallback_shared()
                    self.error = f"sortie audio indisponible : {e}"
                    return self.status()
            self.playing = True
            return self.status()

    def _fallback_shared(self):
        seg = self.current()
        tid, pos = seg[1], self.position()
        path, info = self._resolve(tid)
        keep = self.exclusive
        self.exclusive = False
        try:
            st = self.load(tid, path, info, pos, True)
        finally:
            self.exclusive = keep
        return st

    def pause(self):
        with self.lock:
            self.playing = False
            # closing releases the device so other apps can play while we are paused (exclusive mode)
            pos = self.position()
            seg = self.current()
            self._close()
            if seg:
                path, info = self._resolve(seg[1])
                if path:
                    self._reload_paused(seg[1], path, info, pos)
            return self.status()

    def _reload_paused(self, tid, path, info, pos):
        self._stop_decoder()
        self.eof = False
        self.played = 0
        self.written = 0
        self.segments = [[0, tid, float(pos), float(info.get("dur") or 0)]]
        self.dec_thread = threading.Thread(target=self._decode, args=(path, self.cfg, pos, self.dec_stop), daemon=True)
        self.dec_thread.start()

    def seek(self, pos):
        with self.lock:
            seg = self.current()
            if not seg:
                return self.status()
            path, info = self._resolve(seg[1])
            was = self.playing
            self._close()
            self._reload_paused(seg[1], path, info, max(0.0, float(pos)))
            if was:
                self.play()
            return self.status()

    def stop(self):
        with self.lock:
            self._close()
            self._stop_decoder()
            self.cfg = None
            self.segments = []
            self.playing = False

    def _endpoint(self, AudioUtilities):
        dev = self.cfg["dev"] if self.cfg else self._device_index()
        name = None
        if self.device is not None:
            try:
                name = sd.query_devices(dev)["name"]
            except Exception:
                name = None
        if name:
            for d in AudioUtilities.GetAllDevices():
                if d.FriendlyName == name and getattr(d.state, "value", 1) == 1:
                    return d.EndpointVolume
        return AudioUtilities.GetSpeakers().EndpointVolume

    def _winvol_loop(self):
        """Follows the Windows volume (keys, taskbar wheel, flyout) of the output device.

        In exclusive mode Windows does not apply its own volume, so the engine does it here.
        At 100 % Windows volume the gain is exactly 1 and the stream stays bit-perfect."""
        try:
            import comtypes
            from pycaw.pycaw import AudioUtilities
            comtypes.CoInitialize()
        except Exception:
            return
        ep, key, t_ep = None, None, 0.0
        while True:
            try:
                k = (self.device, self.cfg["dev"] if self.cfg else None)
                now = time.monotonic()
                if ep is None or k != key or now - t_ep > 5:     # default device can change at any time
                    ep, key, t_ep = self._endpoint(AudioUtilities), k, now
                db = float(ep.GetMasterVolumeLevel())
                mute = bool(ep.GetMute())
                self.win_db, self.win_mute = db, mute
                self.win_gain = 0.0 if mute else (1.0 if db >= -0.01 else 10 ** (db / 20))
            except Exception:
                ep = None
            time.sleep(0.08)

    def say(self, mono, sr, timeout=120.0):
        """Mixes a voice (float32 mono, -1..1) into the music while it plays, the music lowered,
        and waits for the end. False when nothing plays (then the device is free for any other app)."""
        cfg = self.cfg
        if not (self.playing and cfg and self.stream):
            return False
        n = int(len(mono) * cfg["sr"] / sr)
        v = np.interp(np.arange(n) * (sr / cfg["sr"]), np.arange(len(mono)), mono).astype(np.float32)
        lead = np.zeros(int(cfg["sr"] * 0.25), np.float32)   # the music goes down first, then he speaks
        self.voice_done.clear()
        self.voice_pos = 0
        self.voice = np.concatenate([lead, v, lead])
        self.voice_done.wait(timeout + len(v) / cfg["sr"])
        return True

    def set_duck(self, level):
        self.duck = max(0.0, min(1.0, float(level)))

    def set_gain(self, g):
        self.gain = max(0.0, min(1.0, float(g)))

    def set_output(self, device, exclusive):
        with self.lock:
            self.device = None if device in (None, "", -1) else int(device)
            self.exclusive = bool(exclusive)
            seg = self.current()
            if not seg:
                return self.status()
            path, info = self._resolve(seg[1])
            was, pos = self.playing, self.position()
            self._close()
            self.cfg = None
            return self.load(seg[1], path, info, pos, was)

    # ---------------------------------------------------------------- state
    resolver = None

    def _resolve(self, tid):
        return self.resolver(tid) if self.resolver else (None, {})

    def current(self):
        seg = None
        for s in self.segments:
            if s[0] <= self.played:
                seg = s
        return seg

    def position(self):
        seg = self.current()
        if not seg or not self.cfg:
            return 0.0
        return seg[2] + (self.played - seg[0]) / self.cfg["sr"]

    def status(self):
        with self.lock:
            seg = self.current()
            cfg = self.cfg or {}
            buffered = (self.written - self.played) / cfg["sr"] if cfg else 0
            return {"gen": self.gen, "tid": seg[1] if seg else None, "pos": self.position(),
                    "dur": seg[3] if seg else 0, "playing": self.playing, "ended": self.ended_gen == self.gen,
                    "loading": self.playing and buffered <= 0 and not self.eof, "error": self.error,
                    "out": {k: cfg.get(k) for k in ("sr", "ch", "dtype", "exclusive", "resample", "src_sr", "dsd")} if cfg else None,
                    "bitperfect": bool(cfg) and cfg.get("exclusive") and not cfg.get("resample") and not cfg.get("dsd")
                                  and self.gain == 1.0 and self.win_gain == 1.0,
                    "winvol": round(self.win_db, 1), "winmute": self.win_mute,
                    "device": self.device, "exclusive_pref": self.exclusive,
                    "underruns": self.underruns, "mmcss": BOOST["mmcss"],
                    "latency": round(self.stream.latency, 3) if self.stream else None}

    def spectrum(self):
        """Like an AnalyserNode: 2048 bytes of dB magnitudes (-100..-30 dB) and 2048 waveform floats."""
        sr = self.cfg["sr"] if self.cfg else 48000
        n = 4096 if sr <= 48000 else 8192 if sr <= 96000 else 16384   # keep ~85 ms of signal at any rate
        x = self.viz[-n:].astype(np.float64)
        mag = np.abs(np.fft.rfft(x * np.hanning(n)))[: n // 2] / n * 2
        if self.spec is None or len(self.spec) != len(mag):
            self.spec = mag
        if self.playing:
            self.spec = self.spec * 0.78 + mag * 0.22
        else:
            self.spec = self.spec * 0.9
        db = 20 * np.log10(np.maximum(self.spec, 1e-12))
        b = np.clip((db + 100) / 70 * 255, 0, 255).astype(np.uint8)
        # fold to 2048 bins spanning 0..sr/2 so the page logic stays rate independent
        if len(b) != 2048:
            b = b.reshape(2048, -1).max(axis=1)
        w = self.viz[-2048:].astype(np.float32)
        head = np.array([sr, 4096], dtype=np.uint32).tobytes()
        return head + b.tobytes() + w.tobytes()
