"""ClipForge as a desktop tray app.

python main.py tray              # tray icon + dashboard on :8787
python main.py tray --every 6    # also auto-run the pipeline every 6 h

Right-click the tray icon for the menu. The web control room runs in a
background thread; pystray owns the main thread (its requirement). If the
pystray/Pillow pair isn't installed, this gracefully degrades to the plain
dashboard (same URL, no icon).
"""
import os
import threading
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path

PROJECT_PORT = 8888


def run_tray(cfg: dict, host: str = "127.0.0.1", port: int = 8787,
             every_h: float = 0.0, config_path: str | None = None) -> None:
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError as e:
        print(f"Tray deps missing ({e}) — install with: pip install -r requirements-tray.txt")
        print("Falling back to the plain dashboard…")
        from .webui import serve
        return serve(cfg, host=host, port=port, every_h=every_h, config_path=config_path)

    from . import webui

    def _icon_img():
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([4, 10, 60, 54], radius=14, fill=(109, 109, 255, 255))
        d.polygon([(27, 21), (45, 32), (27, 43)], fill=(16, 18, 32, 255))
        return img

    webui.Handler.cfg = cfg
    webui.Handler.config_path = Path(config_path or os.environ.get("CLIPFORGE_CONFIG", "config.json"))
    srv = ThreadingHTTPServer((host, port), webui.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # auto-pilot lives in config["schedule"]["every_h"]; the dashboard can
    # turn it on/off live, and --every overrides it for this session.
    persisted = float((cfg.get("schedule") or {}).get("every_h") or 0)
    webui._SCHED["every_h"] = float(every_h or persisted)
    threading.Thread(target=webui._scheduler_loop, args=(cfg,), daemon=True).start()

    url = f"http://{host}:{port}"
    running = {"icon": None}

    def _pause(item):
        with webui._WAKEMUT:
            webui._SCHED["paused"] = not webui._SCHED["paused"]
            if not webui._SCHED["paused"] and webui._SCHED["every_h"]:
                # resuming = re-arm the timer, not an instant catch-up run
                import time
                webui._SCHED["next"] = time.time() + webui._SCHED["every_h"] * 3600
            webui._SCHED["wake"].set()

    def _run_once(item):
        webui._spawn("once", cfg)

    def _run_doctor(item):
        webui._spawn("doctor", cfg)

    def _run_post(item):
        webui._spawn("post", cfg)

    def _run_results(item):
        webui._spawn("results", cfg)

    def _quit(item):
        if item:
            item.stop()
        if running["icon"]:
            running["icon"].stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open control room", lambda i: webbrowser.open(url), default=True),
        pystray.MenuItem("Run pipeline now", _run_once),
        pystray.MenuItem("Run doctor", _run_doctor),
        pystray.MenuItem("Post approved now", _run_post),
        pystray.MenuItem("Collect results", _run_results),
        pystray.MenuItem("Pause scheduled runs",
                         _pause, checked=lambda i: webui._SCHED["paused"]),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", _quit),
    )
    # Windows/tray title must be Latin-1-safe (X11 WM property): plain ASCII only
    icon = pystray.Icon("ClipForge", _icon_img(), f"ClipForge - {url}", menu)
    running["icon"] = icon
    print(f"ClipForge tray running — dashboard {url} (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        icon.run()
    except KeyboardInterrupt:
        _quit(None)
        print("bye")
