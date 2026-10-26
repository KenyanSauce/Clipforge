import json
import os
from pathlib import Path


def load_config(path: str | None = None) -> dict:
    cfg_path = Path(path or os.environ.get("CLIPFORGE_CONFIG", "config.json"))
    cfg = json.loads(cfg_path.read_text())
    data_dir = Path(cfg.get("data_dir", "data"))
    cfg["_paths"] = {
        "data": data_dir,
        "raw": data_dir / "raw",
        "out": data_dir / "out",
        "state": data_dir / "state.json",
        "secrets": Path("secrets"),
    }
    return cfg


def ensure_dirs(cfg: dict) -> None:
    for p in ("data", "raw", "out"):
        Path(cfg["_paths"][p]).mkdir(parents=True, exist_ok=True)
