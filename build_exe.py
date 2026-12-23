"""Builds dist/Ambiance-<version>.exe (single file) with PyInstaller, then installs it.

Uses the StreamHub build venv (pywebview + PyInstaller + Pillow + mutagen + imageio-ffmpeg + pystray):
    & "$env:LOCALAPPDATA\\StreamHub-build\\venv\\Scripts\\python.exe" musique\\build_exe.py

Install = copy to %LOCALAPPDATA%\\Programs\\Ambiance (Ambiance.exe + ffmpeg.exe next to it, kept out of the
onefile so the app starts fast), Desktop and Start menu shortcuts, and an "Ouvrir avec > Ambiance" entry
for the audio formats (current user only, no default app is changed).
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import winreg

from PIL import Image, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "Ambiance-build")
INSTALL = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "Programs", "Ambiance")
sys.path.insert(0, HERE)


def version() -> str:
    with open(os.path.join(HERE, "app.py"), encoding="utf-8") as f:
        return re.search(r'^VERSION = "([\d.]+)"', f.read(), re.M).group(1)


def _squircle(size, n=5.0, pad=28):
    big = size * 4
    img = Image.new("L", (big, big), 0)
    r = big / 2 - pad * 4
    pts = []
    for i in range(720):
        t = 2 * math.pi * i / 720
        c, s = math.cos(t), math.sin(t)
        pts.append((big / 2 + math.copysign(abs(c) ** (2 / n) * r, c),
                    big / 2 + math.copysign(abs(s) ** (2 / n) * r, s)))
    ImageDraw.Draw(img).polygon(pts, fill=255)
    return img.resize((size, size), Image.LANCZOS)


def make_icon(path):
    """White sound bars over a violet to pink to cyan glow."""
    S = 1024
    bg = Image.new("RGB", (S, S), (14, 12, 30))
    glow = Image.new("RGB", (S, S), (0, 0, 0))
    d = ImageDraw.Draw(glow)
    d.ellipse((60, 120, 700, 760), fill=(106, 92, 255))
    d.ellipse((380, 300, 980, 900), fill=(255, 79, 163))
    d.ellipse((300, -80, 900, 420), fill=(42, 212, 255))
    glow = glow.filter(ImageFilter.GaussianBlur(150))
    bg = Image.blend(bg, glow, 0.85).convert("RGBA")
    art = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(art)
    heights = [180, 330, 470, 600, 420, 520, 300, 170]
    w, gap = 62, 34
    x0 = (S - (len(heights) * w + (len(heights) - 1) * gap)) / 2
    for i, h in enumerate(heights):
        x = x0 + i * (w + gap)
        d.rounded_rectangle((x, S / 2 - h / 2, x + w, S / 2 + h / 2), radius=w / 2, fill=(255, 255, 255, 245))
    bg = Image.alpha_composite(bg, art)
    icon = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    icon.paste(bg, (0, 0), _squircle(S))
    icon.resize((256, 256), Image.LANCZOS).save(
        path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def shortcut(lnk, target, icon):
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
          "$s.TargetPath=$env:TARGET;$s.WorkingDirectory=$env:WORKDIR;"
          "$s.IconLocation=$env:ICON;$s.Description='Ambiance, lecteur de musique';$s.Save()")
    env = {**os.environ, "LNK": lnk, "TARGET": target, "WORKDIR": os.path.dirname(target), "ICON": icon}
    subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, env=env)


def register_open_with(exe, icon):
    """Adds Ambiance to the "Ouvrir avec" menu of the audio formats (HKCU only)."""
    import app
    base = r"Software\Classes\Applications\Ambiance.exe"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as k:
        winreg.SetValueEx(k, "FriendlyAppName", 0, winreg.REG_SZ, "Ambiance")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\DefaultIcon") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, icon)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f'"{exe}" "%1"')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\SupportedTypes") as k:
        for ext in sorted(app.AUDIO_EXT):
            winreg.SetValueEx(k, ext, 0, winreg.REG_SZ, "")
    for ext in sorted(app.AUDIO_EXT):
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}\OpenWithList\Ambiance.exe"):
            pass


def main():
    import imageio_ffmpeg
    os.makedirs(BUILD, exist_ok=True)
    v = version()
    icon = os.path.join(BUILD, "ambiance.ico")
    make_icon(icon)
    name = f"Ambiance-{v}"
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", name, "--icon", icon,
        "--add-data", f"{os.path.join(HERE, 'ui.html')}{os.pathsep}.",
        "--add-data", f"{icon}{os.pathsep}.",
        "--collect-submodules", "mutagen",
        "--hidden-import", "pystray._win32",
        "--exclude-module", "imageio_ffmpeg",
        "--paths", HERE,
        "--distpath", os.path.join(HERE, "dist"),
        "--workpath", os.path.join(BUILD, "work"),
        "--specpath", BUILD,
        os.path.join(HERE, "app.py"),
    ], check=True)
    exe = os.path.join(HERE, "dist", f"{name}.exe")

    os.makedirs(INSTALL, exist_ok=True)
    installed = os.path.join(INSTALL, "Ambiance.exe")
    # Ambiance may be running (in the tray now): Windows lets a running exe be renamed, not replaced,
    # so the old files step aside and the new version starts next time.
    for f in ("Ambiance.exe", "ffmpeg.exe"):
        p = os.path.join(INSTALL, f)
        old = p[:-4] + "-ancien.exe"
        try:
            if os.path.exists(old):
                os.remove(old)
        except OSError:
            pass
        try:
            if os.path.exists(p):
                os.replace(p, old)
        except OSError:
            pass
    shutil.copy2(exe, installed)
    shutil.copy2(imageio_ffmpeg.get_ffmpeg_exe(), os.path.join(INSTALL, "ffmpeg.exe"))
    shutil.copy2(icon, os.path.join(INSTALL, "ambiance.ico"))
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    start_menu = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs")
    links = []
    for folder in (desktop, start_menu):
        if os.path.isdir(folder):
            lnk = os.path.join(folder, "Ambiance.lnk")
            shortcut(lnk, installed, os.path.join(INSTALL, "ambiance.ico"))
            links.append(lnk)
    register_open_with(installed, os.path.join(INSTALL, "ambiance.ico"))
    print(json.dumps({"success": True, "version": v, "exe": exe, "installed": installed,
                      "size": os.path.getsize(exe), "shortcuts": links}))


if __name__ == "__main__":
    main()
