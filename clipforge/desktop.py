"""ClipForge as a desktop application — a real window, not a browser tab.

    python main.py desktop            # open the control room in its own window
    python main.py desktop --install  # add a launcher + icon to the app menu

The window is the same control room the browser shows (pywebview over the
system WebKitGTK), so every feature — sources, queue, approvals, scheduler —
works exactly as documented. Two details matter for real use:

- If the dashboard is **already running** (the systemd service usually is), the
  window attaches to it and starts no second server and no second scheduler.
  Two schedulers would mean two runs fighting over one state file.
- If nothing is running, this starts `main.py serve` as a child, waits until it
  answers, and stops it again when the window closes.
"""
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

PROJECT = Path(__file__).resolve().parent.parent


def dashboard_up(url: str, timeout: float = 2.0) -> bool:
    """True when something that speaks the dashboard API answers at `url`."""
    try:
        with urlopen(f"{url}/api/state", timeout=timeout) as r:
            return r.status == 200
    except (URLError, OSError, ValueError):
        return False


def _wait_up(url: str, seconds: float = 40.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if dashboard_up(url):
            return True
        time.sleep(0.5)
    return False


def _start_server(port: int, config_path: str | None) -> subprocess.Popen | None:
    cmd = [sys.executable, str(PROJECT / "main.py"), "serve",
           "--port", str(port), "--host", "127.0.0.1"]
    env = dict(os.environ)
    if config_path:
        env["CLIPFORGE_CONFIG"] = config_path
    try:
        return subprocess.Popen(cmd, cwd=str(PROJECT), env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                                start_new_session=True)
    except OSError as e:
        print(f"[desktop] could not start the dashboard: {e}")
        return None


def _icon(size: int = 256):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = size // 16
    d.rounded_rectangle([pad, pad * 2, size - pad, size - pad * 2],
                        radius=size // 5, fill=(109, 109, 255, 255))
    d.polygon([(size * 0.42, size * 0.33), (size * 0.70, size * 0.50),
               (size * 0.42, size * 0.67)], fill=(16, 18, 32, 255))
    return img


def launcher_entry() -> str:
    """The .desktop file body — a menu entry that opens the window."""
    exe = sys.executable
    return f"""[Desktop Entry]
Type=Application
Name=ClipForge
GenericName=Short-form clip studio
Comment=Cut clips from your sources, review them, and publish
Exec="{exe}" "{PROJECT / 'main.py'}" desktop
Path={PROJECT}
Icon=clipforge
Terminal=false
Categories=AudioVideo;
Keywords=clips;video;tiktok;youtube;shorts;
StartupWMClass=ClipForge
"""


def install_launcher(home: Path | None = None) -> int:
    """Put ClipForge in the application menu (no root, per-user only)."""
    base = Path(home or os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    apps = base / "applications"
    icons = base / "icons/hicolor/256x256/apps"
    apps.mkdir(parents=True, exist_ok=True)
    icons.mkdir(parents=True, exist_ok=True)

    entry = apps / "clipforge.desktop"
    entry.write_text(launcher_entry(), encoding="utf-8")
    entry.chmod(0o755)
    try:
        _icon().save(icons / "clipforge.png")
        icon_note = str(icons / "clipforge.png")
    except Exception as e:  # Pillow missing: the entry still works, just plain
        icon_note = f"no icon ({type(e).__name__})"

    for cmd in (["update-desktop-database", str(apps)], ["gtk-update-icon-cache", "-q", str(base / "icons/hicolor")]):
        try:
            subprocess.run(cmd, check=False, capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass

    print(f"installed: {entry}")
    print(f"icon:      {icon_note}")
    print("ClipForge is now in your application menu (search \"ClipForge\").")
    return 0


def run_desktop(cfg: dict, port: int = 8787, config_path: str | None = None) -> int:
    url = f"http://127.0.0.1:{port}"
    child = None
    if not dashboard_up(url):
        print(f"[desktop] no dashboard on {url} — starting one")
        child = _start_server(port, config_path)
        if child is None or not _wait_up(url):
            print("[desktop] the dashboard did not come up; run "
                  "`python main.py serve` once to see why")
            if child is not None:
                child.terminate()
            return 1
    else:
        print(f"[desktop] attached to the running dashboard at {url}")

    try:
        import webview
    except ImportError:
        print("[desktop] pywebview is not installed — opening your browser instead")
        print("[desktop] for the window: pip install -r requirements-desktop.txt")
        import webbrowser
        webbrowser.open(url)
        if child is not None:
            print("[desktop] dashboard left running in the background")
        return 0

    # GTK derives WM_CLASS from the program name, which would be "main.py":
    # set it so the window matches StartupWMClass and the desktop's icon/rules
    try:
        from gi.repository import GLib
        GLib.set_prgname("ClipForge")
    except Exception:
        pass

    try:
        webview.create_window("ClipForge", url, width=1320, height=900,
                              min_size=(900, 560))
        webview.start()          # blocks until the window is closed
    except Exception as e:
        print(f"[desktop] could not open a window ({type(e).__name__}: {e})")
        print(f"[desktop] the dashboard is still at {url}")
        return 1
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
    return 0
