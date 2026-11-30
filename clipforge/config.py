import json
import os
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent


def _resolve(base: Path, value: str | Path) -> Path:
    p = Path(value)
    return p if p.is_absolute() else base / p


def load_config(path: str | None = None) -> dict:
    explicit = path or os.environ.get("CLIPFORGE_CONFIG")
    # A bare default used to mean "config.json in the shell's directory", so a
    # dashboard started from anywhere opened an empty/absent install. Anchor
    # that default to the project; explicit paths still mean what was typed.
    cfg_path = Path(explicit) if explicit else PROJECT / "config.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["_config_path"] = cfg_path.resolve()
    # data_dir is relative to the config that defines it, not the process cwd,
    # so every launch mode (desktop, serve, service, another folder) uses the
    # same queue and state files.
    base = cfg_path.resolve().parent
    data_dir = _resolve(base, cfg.get("data_dir", "data"))
    cfg["_paths"] = {
        "data": data_dir,
        "raw": data_dir / "raw",
        "out": data_dir / "out",
        "state": data_dir / "state.json",
        "secrets": _resolve(base, "secrets"),
    }
    return cfg


DEFAULT_MAX_RUN_H = 6.0


def max_run_hours(cfg: dict) -> float:
    """system.max_run_hours — a job still running after this is stopped.

    0 (or a negative) disables the automatic stop.
    """
    raw = (cfg.get("system") or {}).get("max_run_hours", DEFAULT_MAX_RUN_H)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_RUN_H


def ai_settings(cfg: dict) -> dict:
    """The `ai` block plus the paths task routing needs.

    Model measurements live in the data dir, but the AI modules are handed only
    the `ai` block. Attaching `_paths` here keeps that lookup working for a real
    run, the dashboard and doctor without teaching scoring about config files.
    The copy is private: saving config re-reads the file, so `_paths` never gets
    written into `ai`.
    """
    ai = dict(cfg.get("ai") or {})
    if cfg.get("_paths"):
        ai["_paths"] = cfg["_paths"]
    return ai


def ensure_dirs(cfg: dict) -> None:
    for p in ("data", "raw", "out"):
        Path(cfg["_paths"][p]).mkdir(parents=True, exist_ok=True)
