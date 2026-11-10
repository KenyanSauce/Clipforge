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


def ensure_dirs(cfg: dict) -> None:
    for p in ("data", "raw", "out"):
        Path(cfg["_paths"][p]).mkdir(parents=True, exist_ok=True)
