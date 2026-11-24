"""Run ClipForge at login, with no terminal and no AI agent involved.

`python main.py serve` is a normal process: close the terminal and it stops.
This module writes the one file each desktop OS needs to start it at login and
restart it if it ever dies, using only what ships with the system — systemd on
Linux, launchd on macOS, Task Scheduler on Windows. No root needed: everything
is per-user, so `python main.py service uninstall` fully removes it.

    python main.py service install          # start at login + keep alive
    python main.py service install --every 6  # ...and auto-run the pipeline
    python main.py service status
    python main.py service uninstall
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

NAME = "clipforge"
LABEL = "com.clipforge.dashboard"
ROOT = Path(__file__).resolve().parent.parent


def _py() -> str:
    """The interpreter that is running this (the venv's, if you used one)."""
    return sys.executable


def _exec_args(port: int, every_h: float, host: str) -> list[str]:
    args = ["main.py", "serve", "--port", str(port), "--host", host]
    if every_h and every_h > 0:
        args += ["--every", f"{every_h:g}"]
    return args


def systemd_unit(port: int, every_h: float, host: str = "127.0.0.1") -> str:
    exe = " ".join([f'"{_py()}"'] + _exec_args(port, every_h, host))
    return f"""[Unit]
Description=ClipForge dashboard + autopilot
After=network-online.target

[Service]
Type=simple
WorkingDirectory={ROOT}
Environment=PYTHONUNBUFFERED=1
ExecStart={exe}
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
"""


def launchd_plist(port: int, every_h: float, host: str = "127.0.0.1") -> str:
    argv = "".join(f"    <string>{a}</string>\n" for a in [_py()] + _exec_args(port, every_h, host))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>
{argv}  </array>
  <key>WorkingDirectory</key><string>{ROOT}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{ROOT}/data/serve.log</string>
  <key>StandardErrorPath</key><string>{ROOT}/data/serve.log</string>
</dict>
</plist>
"""


HEALTH = "clipforge-health"


def health_paths() -> tuple[Path, Path]:
    """(service, timer) for the dashboard health check (systemd only)."""
    base = Path.home() / ".config" / "systemd" / "user"
    return base / f"{HEALTH}.service", base / f"{HEALTH}.timer"


def health_service_unit() -> str:
    exe = " ".join([f'"{_py()}"', "main.py", "healthcheck"])
    return f"""[Unit]
Description=ClipForge dashboard health check

[Service]
Type=oneshot
WorkingDirectory={ROOT}
ExecStart={exe}
"""


def health_timer_unit() -> str:
    return f"""[Unit]
Description=Check the ClipForge dashboard every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=30s
Unit={HEALTH}.service

[Install]
WantedBy=timers.target
"""


def unit_path() -> Path:
    if sys.platform.startswith("win"):
        return Path("schtasks")  # not a file; kept so callers can branch
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    return Path.home() / ".config" / "systemd" / "user" / f"{NAME}.service"


def _user() -> str:
    return os.environ.get("USER") or os.environ.get("LOGNAME") or ""


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def install(port: int = 8787, every_h: float = 0.0, host: str = "127.0.0.1") -> int:
    """Write the login service and start it. Prints exactly what it did."""
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        task = f'"{_py()}" ' + " ".join(_exec_args(port, every_h, host))
        code, out = _run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", "ClipForge",
                          "/TR", task])
        if code != 0:
            print(f"could not create the task: {out}")
            return 1
        print("ClipForge will start at every login (Task Scheduler → ClipForge).")
        return 0

    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        path.write_text(launchd_plist(port, every_h, host), encoding="utf-8")
        _run(["launchctl", "unload", str(path)])
        code, out = _run(["launchctl", "load", "-w", str(path)])
        if code != 0:
            print(f"wrote {path}, but launchctl said: {out}")
            return 1
        print(f"Installed {path} — ClipForge starts at login and restarts if it stops.")
        print(f"Dashboard: http://{host}:{port}")
        return 0

    path.write_text(systemd_unit(port, every_h, host), encoding="utf-8")
    if shutil.which("systemctl") is None:
        print(f"wrote {path} (no systemctl on this machine to enable it)")
        return 0
    _run(["systemctl", "--user", "daemon-reload"])
    code, out = _run(["systemctl", "--user", "enable", "--now", f"{NAME}.service"])
    if code != 0:
        print(f"wrote {path}, but enabling it failed: {out}")
        print("Tip: on a machine without a session bus run `systemctl --user` "
              "from a real login, or use `python main.py serve --detach` + cron.")
        return 1
    print(f"Installed {path} — ClipForge starts at login and restarts if it stops.")
    # The scheduler lives inside the dashboard, so a dashboard that stays down
    # is a silently paused ClipForge. A timer runs `healthcheck`, which reads
    # the heartbeat file and sends one alert (webhook) when the beats stop.
    hsvc, htimer = health_paths()
    hsvc.write_text(health_service_unit(), encoding="utf-8")
    htimer.write_text(health_timer_unit(), encoding="utf-8")
    _run(["systemctl", "--user", "daemon-reload"])
    hcode, hout = _run(["systemctl", "--user", "enable", "--now", f"{HEALTH}.timer"])
    print("Health alert: every 5 min" + (" — one message when the dashboard stops."
                                         if hcode == 0 else
                                         f" — timer NOT enabled ({hout or 'systemctl failed'})."))
    # Linger keeps the *user* systemd instance alive after logout, so the
    # dashboard is up at boot without anyone logging in first.
    code, out = _run(["loginctl", "enable-linger", _user()])
    print("Boot start: yes — runs without a login (lingering enabled)." if code == 0 else
          f"Boot start: only after you log in ({out or 'loginctl enable-linger failed'}).")
    print(f"Dashboard: http://{host}:{port}")
    print("Logs: journalctl --user -u clipforge -f")
    return 0


def uninstall() -> int:
    if sys.platform.startswith("win"):
        code, out = _run(["schtasks", "/Delete", "/F", "/TN", "ClipForge"])
        print(out or "removed the ClipForge task")
        return 0 if code == 0 else 1
    path = unit_path()
    if sys.platform == "darwin":
        _run(["launchctl", "unload", "-w", str(path)])
    else:
        _run(["systemctl", "--user", "disable", "--now", f"{NAME}.service"])
        hsvc, htimer = health_paths()
        _run(["systemctl", "--user", "disable", "--now", f"{HEALTH}.timer"])
        for extra in (hsvc, htimer):
            try:
                extra.unlink(missing_ok=True)
            except OSError:
                pass
        _run(["systemctl", "--user", "daemon-reload"])
    if not path.exists():
        print("nothing installed")
        return 0
    path.unlink()
    print(f"removed {path} — ClipForge no longer starts at login")
    return 0


def status() -> int:
    """Say whether the service exists, and whether it is actually running."""
    if sys.platform.startswith("win"):
        code, out = _run(["schtasks", "/Query", "/TN", "ClipForge"])
        print(out or "no ClipForge task installed")
        return 0 if code == 0 else 1
    path = unit_path()
    if not path.exists():
        print(f"not installed (no {path})")
        print("Turn it on with:  python main.py service install")
        return 1
    print(f"installed: {path}")
    if sys.platform == "darwin":
        code, out = _run(["launchctl", "list", LABEL])
        print(f"running: {out or ('yes' if code == 0 else 'no')}")
        return 0 if code == 0 else 1
    code, out = _run(["systemctl", "--user", "is-active", f"{NAME}.service"])
    print(f"running: {out or ('yes' if code == 0 else 'no')}")
    enabled, _ = _run(["systemctl", "--user", "is-enabled", f"{NAME}.service"])
    print("starts at login: " + ("yes" if enabled == 0
          else "NO — run `python main.py service install`"))
    hcode, hout = _run(["systemctl", "--user", "is-active", f"{HEALTH}.timer"])
    print("health check: " + ("every 5 min" if hcode == 0 else
                             "NOT installed — re-run `python main.py service install`"))
    linger, linger_out = _run(["loginctl", "show-user", _user(), "-p", "Linger"])
    long_lived = linger == 0 and linger_out.strip().endswith("yes")
    print("starts at boot without a login: " + ("yes" if long_lived
          else f"no — run `loginctl enable-linger {_user()}`"))
    print("survives closing the terminal or agent: "
          + ("yes — systemd owns it, not your shell" if code == 0 else
             "no, it is not running right now (it will be restarted by systemd)"))
    return 0 if code == 0 else 1
