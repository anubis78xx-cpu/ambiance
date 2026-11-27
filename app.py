"""Ambiance: a music player with an ambient visual display.

Plays every common audio format at full quality:
- formats the WebView engine decodes itself (MP3, FLAC, WAV, Ogg, Opus, AAC/M4A, WebM) are streamed untouched;
- the others (ALAC, APE, WavPack, WMA, AIFF, DSD dsf/dff, TTA, TAK, Musepack, AC3/DTS, trackers...) are
  decoded by ffmpeg into a lossless FLAC cache (24 bit when the source is above 16 bit), so nothing is lost.

Run:  python app.py [files or folders...]      (needs pywebview, mutagen, imageio-ffmpeg)
Data: %LOCALAPPDATA%\\Ambiance (state, conversion cache)
"""
import base64
import concurrent.futures
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import webview

try:
    from engine import Engine, devices as output_devices
except Exception:   # no sounddevice: the page falls back to the WebView player
    Engine = None
try:
    import mutagen
except ImportError:  # metadata is optional, playback still works
    mutagen = None

VERSION = "2.7"
APP = "Ambiance"
HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLE = getattr(sys, "_MEIPASS", HERE)
EXE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else HERE
DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", HERE), APP)
CACHE_DIR = os.path.join(DATA_DIR, "cache")
STATE_FILE = os.path.join(DATA_DIR, "etat.json")
INSTANCE_FILE = os.path.join(DATA_DIR, "instance.json")
CACHE_LIMIT = 4 * 1024 ** 3
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

NATIVE = {".mp3", ".flac", ".wav", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".mp4", ".webm", ".weba"}
OTHER = {".wma", ".ape", ".wv", ".aif", ".aiff", ".aifc", ".dsf", ".dff", ".tta", ".tak", ".mpc", ".mp+",
         ".mka", ".ac3", ".eac3", ".dts", ".amr", ".au", ".snd", ".caf", ".w64", ".rf64", ".m4b", ".alac",
         ".mp2", ".mpga", ".3gp", ".ra", ".rm", ".shn", ".ofr", ".spx", ".mod", ".xm", ".it", ".s3m",
         ".mptm", ".spc", ".vgm", ".vgz", ".nsf", ".gbs", ".ay", ".gym", ".hes", ".kss"}
AUDIO_EXT = NATIVE | OTHER
LOSSLESS = {"FLAC", "WAV", "AIFF", "ALAC", "APE", "WV", "TTA", "TAK", "W64", "RF64", "CAF", "SHN", "OFR"}
MIME = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav", ".ogg": "audio/ogg",
        ".oga": "audio/ogg", ".opus": "audio/ogg", ".m4a": "audio/mp4", ".mp4": "audio/mp4",
        ".aac": "audio/aac", ".webm": "audio/webm", ".weba": "audio/webm"}

TOKEN = secrets.token_hex(12)
TRACKS = {}            # id -> path
INFOS = {}             # id -> probe() result
COVERS = {}            # id -> (bytes, mime) or None, small cache
LOCKS = {}
LOCKS_GUARD = threading.Lock()
MAIN = {}


# ----------------------------------------------------------------------------------------------
# ffmpeg
# ----------------------------------------------------------------------------------------------
def ffmpeg_exe():
    if "ffmpeg" in MAIN:
        return MAIN["ffmpeg"]
    found = None
    for folder in (EXE_DIR, BUNDLE):
        p = os.path.join(folder, "ffmpeg.exe")
        if os.path.isfile(p):
            found = p
            break
    if not found:
        try:
            import imageio_ffmpeg
            found = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            found = shutil.which("ffmpeg")
    MAIN["ffmpeg"] = found
    return found


def track_id(path):
    return hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def cache_path(path):
    st = os.stat(path)
    key = f"{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}|{VERSION}"
    return os.path.join(CACHE_DIR, hashlib.sha1(key.encode("utf-8", "surrogatepass")).hexdigest() + ".flac")


def transcode(path, info):
    """Lossless decode to FLAC in the cache. Returns the cached file or raises."""
    out = cache_path(path)
    if os.path.isfile(out):
        os.utime(out)
        return out
    tid = track_id(path)
    with LOCKS_GUARD:
        lock = LOCKS.setdefault(tid, threading.Lock())
    with lock:
        if os.path.isfile(out):
            return out
        exe = ffmpeg_exe()
        if not exe:
            raise RuntimeError("ffmpeg introuvable")
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = out + ".part.flac"
        sr = int(info.get("sr") or 0)
        bits = int(info.get("bits") or 0)
        dsd = info.get("codec") == "DSD"
        filters = []
        if dsd:
            # DSD decodes to 352.8 kHz+ float: band-limit the ultrasonic noise, keep a hi-res PCM rate.
            filters.append("aresample=176400:filter_size=256:phase_shift=12:cutoff=0.97:dither_method=triangular_hp")
            filters.append("lowpass=f=50000:poles=2")
        elif sr > 192000:
            target = 176400 if sr % 44100 == 0 else 192000
            filters.append(f"aresample={target}:filter_size=256:phase_shift=12:cutoff=0.97")
        fmt = "s16" if (0 < bits <= 16 and not dsd and not filters) else "s32"
        cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", path,
               "-map", "0:a:0", "-vn", "-map_metadata", "-1"]
        if filters:
            cmd += ["-af", ",".join(filters)]
        cmd += ["-c:a", "flac", "-compression_level", "1", "-sample_fmt", fmt, tmp]
        r = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
        if r.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 100:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[-400:])
        os.replace(tmp, out)
        return out


def clean_cache():
    try:
        files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR)]
    except OSError:
        return
    for f in files:
        if f.endswith(".part.flac"):
            try:
                os.remove(f)
            except OSError:
                pass
    files = sorted((f for f in files if os.path.isfile(f)), key=lambda f: os.stat(f).st_mtime)
    total = sum(os.path.getsize(f) for f in files)
    while files and total > CACHE_LIMIT:
        f = files.pop(0)
        total -= os.path.getsize(f)
        try:
            os.remove(f)
        except OSError:
            pass


# ----------------------------------------------------------------------------------------------
# Metadata
# ----------------------------------------------------------------------------------------------
TAG_KEYS = {
    "title": ("title", "tit2", "\xa9nam", "wm/title"),
    "artist": ("artist", "tpe1", "\xa9art", "author", "wm/albumartist", "albumartist", "tpe2", "aart"),
    "album": ("album", "talb", "\xa9alb", "wm/albumtitle"),
    "track": ("tracknumber", "track", "trck", "trkn", "wm/tracknumber"),
    "disc": ("discnumber", "disc", "tpos", "disk", "wm/partofset"),
    "year": ("date", "year", "tdrc", "tyer", "\xa9day", "wm/year"),
}


def _tag_text(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    if isinstance(v, tuple):
        v = v[0]
    if hasattr(v, "text") and not isinstance(v, str):
        t = v.text
        v = t[0] if isinstance(t, (list, tuple)) and t else t
    if hasattr(v, "value") and not isinstance(v, (str, bytes)):
        v = v.value
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    return str(v).strip().strip("\x00")


def _read_tags(tags):
    out = {}
    if not tags:
        return out
    try:
        items = list(tags.items())
    except Exception:
        return out
    low = {}
    for k, v in items:
        k = str(k).lower()
        low.setdefault(k, v)
        low.setdefault(k.split(":")[0], v)
    for field, keys in TAG_KEYS.items():
        for k in keys:
            if k in low:
                try:
                    txt = _tag_text(low[k])
                except Exception:
                    continue
                if txt:
                    out[field] = txt
                    break
    return out


def _num(s):
    m = re.match(r"\s*\(?(\d+)", str(s or ""))
    return int(m.group(1)) if m else 0


def probe(path):
    path = os.path.abspath(path)
    ext = os.path.splitext(path)[1].lower()
    tid = track_id(path)
    TRACKS[tid] = path
    info = {"id": tid, "path": path, "ext": ext, "title": os.path.splitext(os.path.basename(path))[0],
            "artist": "", "album": "", "track": 0, "disc": 0, "year": "", "dur": 0,
            "sr": 0, "bits": 0, "kbps": 0, "ch": 0, "codec": ext.lstrip(".").upper()}
    if ext in (".aif", ".aifc"):
        info["codec"] = "AIFF"
    if ext in (".dsf", ".dff"):
        info["codec"] = "DSD"
    f = None
    if mutagen:
        try:
            f = mutagen.File(path)
        except Exception:
            f = None
    if f is not None:
        i = getattr(f, "info", None)
        if i is not None:
            info["dur"] = float(getattr(i, "length", 0) or 0)
            info["sr"] = int(getattr(i, "sample_rate", 0) or 0)
            info["bits"] = int(getattr(i, "bits_per_sample", 0) or getattr(i, "bits_per_raw_sample", 0) or 0)
            info["kbps"] = int((getattr(i, "bitrate", 0) or 0) / 1000)
            info["ch"] = int(getattr(i, "channels", 0) or 0)
            codec = str(getattr(i, "codec", "") or "").lower()
            if codec.startswith("alac"):
                info["codec"] = "ALAC"
            elif codec.startswith("mp4a") and ext in (".m4a", ".mp4", ".m4b"):
                info["codec"] = "AAC"
        tags = _read_tags(getattr(f, "tags", None))
        for k in ("title", "artist", "album", "year"):
            if tags.get(k):
                info[k] = tags[k]
        info["track"] = _num(tags.get("track"))
        info["disc"] = _num(tags.get("disc"))
        if info["year"]:
            info["year"] = info["year"][:4]
    info["native"] = ext in NATIVE and info["codec"] != "ALAC" and ext != ".m4b"
    info["lossless"] = info["codec"] in LOSSLESS or info["codec"] == "DSD"
    INFOS[tid] = info
    return info


def resolve(tid):
    path = TRACKS.get(tid)
    if not path:
        return None, {}
    return path, INFOS.get(tid) or probe(path)


def _picture_from_flac_block(data):
    try:
        from mutagen.flac import Picture
        p = Picture(data)
        return p.data, p.mime or "image/jpeg"
    except Exception:
        return None


def embedded_cover(path):
    if not mutagen:
        return None
    try:
        f = mutagen.File(path)
    except Exception:
        return None
    if f is None:
        return None
    pics = getattr(f, "pictures", None)
    if pics:
        front = [p for p in pics if getattr(p, "type", 0) == 3] or pics
        return front[0].data, front[0].mime or "image/jpeg"
    tags = getattr(f, "tags", None)
    if not tags:
        return None
    try:
        if hasattr(tags, "getall"):
            apic = tags.getall("APIC")
            if apic:
                front = [a for a in apic if getattr(a, "type", 0) == 3] or apic
                return front[0].data, front[0].mime or "image/jpeg"
        keys = {str(k).lower(): k for k in tags.keys()}
        if "covr" in keys:
            c = tags[keys["covr"]][0]
            mime = "image/png" if getattr(c, "imageformat", 13) == 14 else "image/jpeg"
            return bytes(c), mime
        if "metadata_block_picture" in keys:
            return _picture_from_flac_block(base64.b64decode(tags[keys["metadata_block_picture"]][0]))
        if "wm/picture" in keys:
            raw = tags[keys["wm/picture"]][0].value
            size = struct.unpack_from("<I", raw, 1)[0]
            pos, parts = 5, []
            for _ in range(2):
                end = pos
                while raw[end:end + 2] != b"\x00\x00":
                    end += 2
                parts.append(raw[pos:end].decode("utf-16-le", "replace"))
                pos = end + 2
            return raw[pos:pos + size], parts[0] or "image/jpeg"
        for k in ("cover art (front)", "cover art (other)"):
            if k in keys:
                raw = tags[keys[k]].value
                return raw[raw.index(b"\x00") + 1:], "image/jpeg"
    except Exception:
        return None
    return None


def folder_cover(path):
    folder = os.path.dirname(path)
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    imgs = [n for n in names if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))]
    if not imgs:
        return None
    prefer = ("cover", "folder", "front", "album", "pochette")
    imgs.sort(key=lambda n: (not n.lower().startswith(prefer), n.lower()))
    p = os.path.join(folder, imgs[0])
    try:
        with open(p, "rb") as fh:
            return fh.read(), mimetypes.guess_type(p)[0] or "image/jpeg"
    except OSError:
        return None


def cover(tid):
    if tid in COVERS:
        return COVERS[tid]
    path = TRACKS.get(tid)
    c = None
    if path:
        c = embedded_cover(path) or folder_cover(path)
    if len(COVERS) > 80:
        COVERS.pop(next(iter(COVERS)))
    COVERS[tid] = c
    return c


def wallpaper_file():
    """Current desktop wallpaper image (registry path, else the copy Windows keeps)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            p = winreg.QueryValueEx(k, "WallPaper")[0]
        if p and os.path.isfile(p):
            return p
    except OSError:
        pass
    p = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Themes", "TranscodedWallpaper")
    return p if os.path.isfile(p) else None


def wallpaper_palette():
    """Three colours of the wallpaper, most present and vivid first, as [r, g, b] lists."""
    import colorsys
    from PIL import Image
    p = wallpaper_file()
    if not p:
        return []
    im = Image.open(p).convert("RGB").resize((64, 36))
    q = im.quantize(10)
    pal = q.getpalette()
    scored = []
    for n, i in q.getcolors():
        rgb = pal[i * 3:i * 3 + 3]
        h, l, s = colorsys.rgb_to_hls(*(v / 255 for v in rgb))
        if s < 0.12 or l < 0.02:
            continue
        scored.append((n * (0.2 + s), h, s, rgb))
    scored.sort(reverse=True)
    out = []
    for _, h, s, rgb in scored:
        if all(min(abs(h - o[0]), 1 - abs(h - o[0])) > 0.03 or abs(s - o[1]) > 0.25 for o in out):
            out.append((h, s, rgb))
        if len(out) == 3:
            break
    return [o[2] for o in out]


def scan(paths):
    files = []
    for p in paths:
        if not p:
            continue
        p = os.path.abspath(p)
        if os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs.sort(key=str.lower)
                for n in sorted(names, key=str.lower):
                    if os.path.splitext(n)[1].lower() in AUDIO_EXT:
                        files.append(os.path.join(root, n))
        elif os.path.isfile(p):
            files.append(p)
    seen, unique = set(), []
    for f in files:
        k = os.path.normcase(f)
        if k not in seen:
            seen.add(k)
            unique.append(f)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        infos = list(pool.map(probe, unique))
    order = {f: i for i, f in enumerate(unique)}
    infos.sort(key=lambda t: (os.path.dirname(t["path"]).lower(), t["disc"] or 1,
                              t["track"] or 10 ** 6, order[t["path"]]))
    return infos


# ----------------------------------------------------------------------------------------------
# Local HTTP server (same origin as the page, so the Web Audio analyser can read the samples)
# ----------------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _file(self, path, ctype):
        size = os.path.getsize(path)
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            if start >= size:
                return self._send(416, extra={"Content-Range": f"bytes */{size}"})
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        if not parts or parts[0] != TOKEN:
            return self._send(404)
        try:
            if len(parts) == 1:
                with open(os.path.join(BUNDLE, "ui.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            kind, tid = parts[1], parts[2] if len(parts) > 2 else ""
            eng = MAIN.get("engine")
            if kind == "v":
                return self._send(200, eng.spectrum() if eng else b"", "application/octet-stream")
            if kind == "s":
                return self._send(200, json.dumps(eng.status() if eng else {}).encode(), "application/json")
            path = TRACKS.get(tid)
            if kind == "w":
                wp = wallpaper_file()
                if not wp:
                    return self._send(404)
                with open(wp, "rb") as fh:
                    return self._send(200, fh.read(), mimetypes.guess_type(wp)[0] or "image/jpeg")
            if kind == "c":
                c = cover(tid)
                return self._send(200, c[0], c[1]) if c else self._send(404)
            if not path or not os.path.isfile(path):
                return self._send(404)
            if kind == "a":
                ext = os.path.splitext(path)[1].lower()
                return self._file(path, MIME.get(ext, "application/octet-stream"))
            if kind == "t":
                info = probe(path)
                try:
                    out = transcode(path, info)
                except Exception as e:
                    return self._send(500, str(e).encode("utf-8", "replace"))
                return self._file(out, "audio/flac")
            return self._send(404)
        except (ConnectionError, BrokenPipeError):
            pass

    def do_POST(self):
        parts = self.path.strip("/").split("/")
        n = int(self.headers.get("Content-Length") or 0)
        if parts == [TOKEN, "ctl"]:  # remote control: play, pause, next, prev, volume, now
            body = json.loads(self.rfile.read(n) or b"{}")
            win = MAIN.get("win")
            try:
                res = win.evaluate_js("window.remoteCtl ? window.remoteCtl(%s, %s) : null"
                                      % (json.dumps(str(body.get("cmd") or "now")), json.dumps(body.get("value"))))
            except Exception as e:  # noqa: BLE001 - window not ready yet
                res = {"error": str(e)}
            return self._send(200, json.dumps(res or {}).encode(), "application/json")
        if parts != [TOKEN, "open"]:
            return self._send(404)
        paths = json.loads(self.rfile.read(n) or b"[]")
        self._send(200, b"ok")
        threading.Thread(target=push_paths, args=(paths, True), daemon=True).start()


def push_paths(paths, play):
    infos = scan(paths)
    win = MAIN.get("win")
    if win and infos:
        win.evaluate_js(f"window.addFromPython && window.addFromPython({json.dumps(infos)}, {json.dumps(play)})")
        try:
            win.restore()
            win.show()
        except Exception:
            pass


# ----------------------------------------------------------------------------------------------
# API for the page (window.pywebview.api.*)
# ----------------------------------------------------------------------------------------------
FILTER = "Fichiers audio (" + ";".join("*" + e for e in sorted(AUDIO_EXT)) + ")"


def _dialog(kind):
    fd = getattr(webview, "FileDialog", None)
    if fd is not None:
        return getattr(fd, kind)
    return {"OPEN": webview.OPEN_DIALOG, "FOLDER": webview.FOLDER_DIALOG}[kind]


class Api:
    def version(self):
        return VERSION

    # native engine -------------------------------------------------------------------------
    def eng_available(self):
        return MAIN.get("engine") is not None

    def eng_load(self, tid, seek=0, autoplay=True):
        path, info = resolve(tid)
        if not path or not os.path.isfile(path):
            return {"error": "fichier introuvable"}
        return MAIN["engine"].load(tid, path, info, float(seek or 0), bool(autoplay))

    def eng_queue(self, tid):
        path, info = resolve(tid) if tid else (None, {})
        MAIN["engine"].queue(tid if path else None, path, info)
        return True

    def eng_play(self):
        return MAIN["engine"].play()

    def eng_pause(self):
        return MAIN["engine"].pause()

    def eng_seek(self, pos):
        return MAIN["engine"].seek(pos)

    def eng_gain(self, g):
        MAIN["engine"].set_gain(g)
        return True

    def eng_devices(self):
        try:
            return output_devices()
        except Exception:
            return []

    def eng_output(self, device, exclusive):
        return MAIN["engine"].set_output(device, exclusive)

    def load_state(self):
        try:
            with open(STATE_FILE, encoding="utf-8") as fh:
                st = json.load(fh)
        except Exception:
            st = {}
        tracks = []
        for t in st.get("playlist", []):
            p = t.get("path")
            if p and os.path.isfile(p):
                TRACKS[t["id"]] = p
                tracks.append(t)
        st["playlist"] = tracks
        return st

    def save_state(self, st):
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
        return True

    def pick_files(self):
        r = MAIN["win"].create_file_dialog(_dialog("OPEN"), allow_multiple=True,
                                           file_types=(FILTER, "Tous les fichiers (*.*)"))
        return scan(list(r or []))

    def pick_folder(self):
        r = MAIN["win"].create_file_dialog(_dialog("FOLDER"))
        return scan(list(r or []))

    def wallpaper_colors(self):
        try:
            return wallpaper_palette()
        except Exception:
            return []

    def add_paths(self, paths):
        return scan(paths)

    def fullscreen(self):
        MAIN["win"].toggle_fullscreen()
        return True

    def reveal(self, tid):
        p = TRACKS.get(tid)
        if p:
            subprocess.Popen(["explorer", "/select,", p])
        return True


def on_drop(e):
    try:
        files = e.get("dataTransfer", {}).get("files", [])
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
    except Exception:
        paths = []
    if paths:
        threading.Thread(target=push_paths, args=(paths, False), daemon=True).start()


def bind(win):
    try:
        from webview.dom import DOMEventHandler
        win.dom.document.events.dragover += DOMEventHandler(lambda e: None, True, True)
        win.dom.document.events.drop += DOMEventHandler(on_drop, True, True)
    except Exception:
        pass
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args:
        time.sleep(0.8)
        push_paths(args, True)


def forward_to_running(paths):
    """Single instance: hand the files to an already open player. True if it took them."""
    try:
        with open(INSTANCE_FILE, encoding="utf-8") as fh:
            inst = json.load(fh)
        req = urllib.request.Request(f"http://127.0.0.1:{inst['port']}/{inst['token']}/open",
                                     data=json.dumps([os.path.abspath(p) for p in paths]).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if forward_to_running(args):
        return
    threading.Thread(target=clean_cache, daemon=True).start()
    if Engine is not None and ffmpeg_exe():
        try:
            MAIN["engine"] = Engine(ffmpeg_exe())
            MAIN["engine"].resolver = resolve
        except Exception:
            MAIN["engine"] = None
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with open(INSTANCE_FILE, "w", encoding="utf-8") as fh:
        json.dump({"port": port, "token": TOKEN, "pid": os.getpid()}, fh)
    MAIN["win"] = webview.create_window(APP, f"http://127.0.0.1:{port}/{TOKEN}/", js_api=Api(),
                                        width=1280, height=800, min_size=(760, 520),
                                        background_color="#05060a", text_select=False)
    webview.start(bind, MAIN["win"], private_mode=False, storage_path=os.path.join(DATA_DIR, "navigateur"))
    if MAIN.get("engine"):
        MAIN["engine"].stop()
    try:
        os.remove(INSTANCE_FILE)
    except OSError:
        pass


if __name__ == "__main__":
    main()
