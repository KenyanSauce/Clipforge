"""Local credential store — link your accounts from the dashboard.

Accounts used to need environment variables (or editing code). Now the
dashboard saves them into secrets/credentials.json (0600 perms) and every
poster/metrics module reads through creds.get(). Real environment variables
still win when set, so CI/GitHub-Actions setups keep working unchanged.
"""
import json
import os
import threading
from pathlib import Path

from .locking import store_lock

PROJECT = Path(__file__).resolve().parent.parent
_LOCK = threading.Lock()

# Every credential the GUI can set: name -> where it is used
KNOWN = [
    "TIKTOK_ACCESS_TOKEN",
    "TIKTOK_REFRESH_TOKEN", "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET",
    "META_APP_ID", "META_APP_SECRET", "META_USER_TOKEN",
    "GOOGLE_CLIENT_SECRETS_DATA",  # pasted client_secret.json from the GUI
    "IG_PAGE_ID", "IG_PAGE_TOKEN", "IG_PUBLIC_VIDEOS_BASE_URL",
    "FB_PAGE_ID", "FB_PAGE_TOKEN",
    "PEXELS_API_KEY", "PIXABAY_API_KEY",
    "AI_API_KEY",  # optional LLM moment ranking (see clipforge/scoring.py)
    # Instagram Reels need the video at a public URL; with these two set the
    # clip is hosted automatically on a release in your own repo.
    "GITHUB_HOST_TOKEN", "GITHUB_HOST_REPO",
]


def project_path(value: str | Path) -> Path:
    """Resolve a file against the install, not the shell's current directory.

    The desktop/tray entry points chdir into the project, but `serve` keeps the
    caller's directory. Anchoring relative paths here means the dashboard, the
    desktop window and every spawned pipeline run read and write one secrets/
    folder no matter where the process was started from.
    """
    p = Path(value)
    return p if p.is_absolute() else PROJECT / p


def path_from_env(env_var: str, default: str) -> Path:
    """A configurable file path; relative values stay inside the project."""
    return project_path(os.environ.get(env_var, default))


def store_path() -> Path:
    return path_from_env("CLIPFORGE_CREDS_FILE", "secrets/credentials.json")


def get(name: str) -> str | None:
    """Read one credential: real env var first, then the GUI-saved store."""
    v = os.environ.get(name)
    if v:
        return v
    data = _load()
    v = data.get(name)
    return v or None


def has(name: str) -> bool:
    return bool(get(name))


def stored(name: str) -> str | None:
    """The value in the store itself, ignoring environment overrides."""
    return _load().get(name) or None


def set_many(values: dict[str, str], clear_empty: bool = True) -> None:
    """Save credentials from the GUI. Empty value = remove that entry.

    The thread lock only covers this process; the sidecar file lock covers the
    desktop and web dashboard when they are separate server processes. The
    store is re-read *inside* the lock so a save in one cannot overwrite a key
    saved in the other a moment earlier.
    """
    with _LOCK, store_lock(store_path()):
        data = _load()
        for name, value in (values or {}).items():
            value = str(value or "").strip()
            if value:
                data[name] = value
            elif clear_empty:
                data.pop(name, None)
        _write(data)


def masked_snapshot() -> dict:
    """GUI view of every known credential: set/missing + a masked preview."""
    out = {}
    for name in KNOWN:
        v = get(name)
        out[name] = {
            "from_env": bool(os.environ.get(name)),
            "set": bool(v),
            "hint": _mask(v) if v else "",
        }
    return out


def _load() -> dict:
    p = store_path()
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write(data: dict) -> None:
    p = store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    try:
        os.chmod(tmp, 0o600)  # only the owner may read it
    except OSError:
        pass
    try:
        os.replace(tmp, p)  # a crash can never leave a half-written store
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _mask(v: str) -> str:
    if not v:
        return ""
    tail = v[-4:] if len(v) > 8 else ""
    return ("•" * 8) + tail if tail else ("•" * len(v))
