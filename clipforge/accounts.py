"""Multiple accounts per platform (up to 10), with per-account daily quotas.

Why: one account posting everything caps your reach and looks repetitive. With
several accounts per app the same batch can reach different audiences — but only
if each account gets *different* clips.

That guarantee comes from the state model, not from bookkeeping here: a clip is
posted at most once per platform (`state.posted[platform]`), so two TikTok
accounts can never publish the same video. This module decides *which* account
gets a given clip: the one with the fewest posts today, tie-broken by a stable
hash of the clip key, so consecutive clips naturally fan out across accounts.

Credentials for extra accounts live in the same 0600 store as everything else,
under "<NAME>__<account_id>" keys. The first ("default") account keeps using the
plain names, so existing env-var setups and single-account dashboards work with
no migration.
"""
import hashlib
import json
import os
import re
import threading
from pathlib import Path

from . import creds
from .locking import store_lock

# Credentials each platform needs to post, per account.
ACCOUNT_CREDS = {
    "tiktok": ["TIKTOK_ACCESS_TOKEN"],
    "youtube": ["YOUTUBE_TOKEN_FILE"],  # each account = its own OAuth token file
    "instagram": ["IG_PAGE_ID", "IG_PAGE_TOKEN", "IG_PUBLIC_VIDEOS_BASE_URL"],
    "facebook": ["FB_PAGE_ID", "FB_PAGE_TOKEN"],
}
# Optional per-account values: not needed to post, but enable extra behaviour
# (TikTok's refresh token lets the access token renew itself every 24 h).
OPTIONAL_CREDS = {"tiktok": ["TIKTOK_REFRESH_TOKEN"]}
LABELS = {"tiktok": "TikTok", "youtube": "YouTube", "instagram": "Instagram",
          "facebook": "Facebook"}
MAX_PER_PLATFORM = 10
DEFAULT_ID = "default"
_LOCK = threading.Lock()


def store_path() -> Path:
    return creds.path_from_env("CLIPFORGE_ACCOUNTS_FILE", "secrets/accounts.json")


def default_token_file() -> Path:
    """Where the primary YouTube account's OAuth token lives."""
    return creds.path_from_env("YOUTUBE_TOKEN_FILE", "secrets/token_youtube.json")


def token_file_for(account_id: str) -> Path:
    if not account_id or account_id == DEFAULT_ID:
        return default_token_file()
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", account_id)
    return creds.store_path().parent / f"token_youtube_{safe}.json"


# ------------------------------------------------------------------ storage ---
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
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _ensure(data: dict, platform: str) -> list[dict]:
    """Persist the implicit primary account the first time a platform is edited."""
    if not data.get(platform):
        data[platform] = [{"id": DEFAULT_ID, "label": "Primary", "enabled": True}]
    return data[platform]


def accounts(platform: str) -> list[dict]:
    """Every account configured for a platform (always at least the primary)."""
    stored = _load().get(platform) or []
    if not stored:
        stored = [{"id": DEFAULT_ID, "label": "Primary", "enabled": True}]
    out = []
    for a in stored:
        a = dict(a)
        aid = a.get("id") or DEFAULT_ID
        a["id"] = aid
        a.setdefault("label", "Primary" if aid == DEFAULT_ID else aid)
        a.setdefault("enabled", True)
        if a.get("max_per_day") is not None:
            try:
                a["max_per_day"] = max(0, min(MAX_PER_PLATFORM, int(a["max_per_day"])))
            except (TypeError, ValueError):
                a["max_per_day"] = None
        out.append(a)
    return out


def _slug(platform: str, label: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (label or "").lower()).strip("-") or platform
    cand, n = base, 2
    while cand in taken:
        cand, n = f"{base}-{n}", n + 1
    return cand


def add(platform: str, label: str = "") -> dict:
    """Create a new account for a platform (max 10). Returns the new record."""
    if platform not in ACCOUNT_CREDS:
        raise ValueError(f"unknown platform {platform}")
    with _LOCK, store_lock(store_path()):
        data = _load()
        rows = _ensure(data, platform)
        if len(rows) >= MAX_PER_PLATFORM:
            raise ValueError(f"{LABELS[platform]} already has {MAX_PER_PLATFORM} accounts (the maximum)")
        aid = _slug(platform, label, {r.get("id") for r in rows})
        rec = {"id": aid, "label": label or f"Account {len(rows) + 1}", "enabled": True}
        rows.append(rec)
        _write(data)
    return rec


def update(platform: str, account_id: str, **fields) -> dict:
    """Change label / enabled / max_per_day (None = inherit the platform default)."""
    with _LOCK, store_lock(store_path()):
        data = _load()
        rows = _ensure(data, platform)
        for rec in rows:
            if rec.get("id") != account_id:
                continue
            if "label" in fields and fields["label"]:
                rec["label"] = str(fields["label"]).strip()[:40]
            if "enabled" in fields:
                rec["enabled"] = bool(fields["enabled"])
            if "max_per_day" in fields:
                v = fields["max_per_day"]
                if v is None or v == "":
                    rec.pop("max_per_day", None)
                else:
                    n = int(v)
                    if not 0 <= n <= MAX_PER_PLATFORM:
                        raise ValueError("posts per day must be 0-10 for one account")
                    rec["max_per_day"] = n
            if "accepts" in fields:
                rec["accepts"] = _clean_accepts(fields["accepts"])
            # Which channel a token belongs to, recorded after the token is read
            # back from Google — two channels on one login are otherwise
            # indistinguishable from the dashboard.
            for f in ("channel", "channel_id"):
                if f in fields:
                    v = str(fields[f] or "").strip()[:120]
                    if v:
                        rec[f] = v
                    else:
                        rec.pop(f, None)
            _write(data)
            return rec
    raise ValueError(f"unknown account {account_id} on {platform}")


ACCEPT_FIELDS = ("genres", "types", "series", "sources")


def _clean_accepts(raw) -> dict:
    """Normalise an account's routing filter. Empty lists mean 'accepts all'."""
    out: dict = {}
    for field in ACCEPT_FIELDS:
        values = (raw or {}).get(field) if isinstance(raw, dict) else None
        if isinstance(values, str):
            values = values.split(",")
        clean = [str(v).strip() for v in (values or []) if str(v).strip()]
        if clean:
            out[field] = clean[:20]
    return out


def accepts(account: dict, clip: dict | None) -> bool:
    """Does this account handle this kind of clip?

    `accepts` on an account is {genres:[], types:[], series:[], sources:[]}; an
    empty or missing list means "any". This is how one page can run only movie
    promos from one studio while another posts sitcom highlights — or only
    reaction clips from a single creator.
    """
    rule = (account or {}).get("accepts") or {}
    if not rule or not clip:
        return True
    pairs = (("genres", clip.get("genre")), ("types", clip.get("content_type")),
             ("series", clip.get("series")), ("sources", clip.get("source_name")))
    for field, value in pairs:
        allowed = [str(x).lower() for x in (rule.get(field) or []) if str(x).strip()]
        if allowed and str(value or "").lower() not in allowed:
            return False
    return True


def remove(platform: str, account_id: str) -> None:
    """Delete an account and its saved credentials. The primary cannot go."""
    if account_id == DEFAULT_ID:
        raise ValueError("the primary account cannot be removed — turn it off instead")
    with _LOCK, store_lock(store_path()):
        data = _load()
        rows = _ensure(data, platform)
        keep = [r for r in rows if r.get("id") != account_id]
        if len(keep) == len(rows):
            raise ValueError(f"unknown account {account_id} on {platform}")
        data[platform] = keep
        _write(data)
    clear_creds(platform, account_id, _names(platform))


# -------------------------------------------------------------- credentials ---
def _key(name: str, account_id: str) -> str:
    return name if account_id == DEFAULT_ID else f"{name}__{account_id}"


def _names(platform: str) -> list[str]:
    return ACCOUNT_CREDS.get(platform, []) + OPTIONAL_CREDS.get(platform, [])


def set_creds(platform: str, account_id: str, values: dict) -> None:
    """Save one account's credentials (empty values are ignored, as elsewhere)."""
    data = {}
    for name in _names(platform):
        v = (values.get(name) or "").strip()
        if v:
            data[_key(name, account_id)] = v
    if data:
        creds.set_many(data)
        from . import tokens  # local import: tokens imports this module
        tokens.mark_saved(platform, account_id)


def clear_creds(platform: str, account_id: str, names: list[str]) -> None:
    keys = {_key(n, account_id): "" for n in names}
    if keys:
        creds.set_many(keys, clear_empty=True)


def resolved(platform: str, account: dict) -> dict:
    """Concrete credential values for one account (None where missing)."""
    aid = (account or {}).get("id") or DEFAULT_ID
    out: dict = {}
    for name in _names(platform):
        if platform == "youtube":
            out[name] = str(token_file_for(aid))
            continue
        v = creds.get(_key(name, aid)) if aid != DEFAULT_ID else creds.get(name)
        out[name] = v
    return out


def missing(platform: str, account: dict) -> list[str]:
    """Which credentials this account still needs (empty list = ready to post)."""
    out = []
    vals = resolved(platform, account)
    for name in ACCOUNT_CREDS.get(platform, []):
        v = vals.get(name)
        if not v:
            out.append(name)
        elif platform == "youtube" and not Path(v).exists():
            out.append("OAuth token (click Connect)")
    return out


def status(platform: str, posted_today: dict | None = None,
           default_cap: int = 0) -> list[dict]:
    """Dashboard view of every account: quota, usage today, readiness, token age."""
    from . import tokens  # local import: tokens imports this module
    counts = posted_today or {}
    out = []
    for a in accounts(platform):
        miss = missing(platform, a)
        cap = quota(a, default_cap)
        out.append({
            "id": a["id"],
            "label": a.get("label") or a["id"],
            "enabled": bool(a.get("enabled", True)),
            "max_per_day": cap,
            "override": a.get("max_per_day"),
            "accepts": a.get("accepts") or {},
            "posted_today": int(counts.get(a["id"], 0)),
            "missing": miss,
            "ready": not miss,
            "is_default": a["id"] == DEFAULT_ID,
            "channel": a.get("channel") or "",
            "channel_id": a.get("channel_id") or "",
            "token": tokens.health(platform, a["id"]),
        })
    return out


# ------------------------------------------------------------------- quotas ---
def quota(account: dict, default_cap: int = 0) -> int:
    """Posts/day allowed for one account: its own setting, else the platform's."""
    v = (account or {}).get("max_per_day")
    if v is None:
        return max(0, int(default_cap or 0))
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return max(0, int(default_cap or 0))


def usable(platform: str, rows: list[dict]) -> list[dict]:
    """Accounts that are switched on and have every credential saved."""
    return [a for a in rows if a.get("enabled", True) and not missing(platform, a)]


def _tiebreak(key: str, account_id: str) -> str:
    return hashlib.sha1(f"{key}|{account_id}".encode()).hexdigest()


def specificity(account: dict) -> int:
    """How many filters this page sets — a lane beats a catch-all.

    An account with no filters accepts everything, which is useful as a
    fallback but must not compete with a page that was set up for exactly this
    kind of clip; otherwise a "trailers only" page only gets half the teasers
    and the catch-all takes the rest.
    """
    rule = (account or {}).get("accepts") or {}
    return sum(1 for field in ACCEPT_FIELDS if [v for v in (rule.get(field) or []) if str(v).strip()])


def choose(rows: list[dict], used_today: dict[str, int], key: str,
           default_cap: int = 0, clip: dict | None = None) -> dict | None:
    """Pick which account should post this clip, or None if none can.

    `rows` must already be filtered to enabled accounts with credentials
    (see `usable`). Accounts whose `accepts` rule does not match the clip are
    skipped entirely, so a page set up for movie promos never receives a
    sitcom highlight. Among pages that do match, the **most specific** wins (a
    lane beats a catch-all page), then the fewest posts today, which spreads
    load through the day; ties break on a stable hash of the clip id, so
    consecutive clips land on different accounts instead of filling one before
    touching the next.
    """
    candidates = [a for a in rows if accepts(a, clip)]
    if not candidates:
        return None
    under = [a for a in candidates
             if (c := quota(a, default_cap)) <= 0 or used_today.get(a["id"], 0) < c]
    if not under:
        return None
    return min(under, key=lambda a: (-specificity(a), used_today.get(a["id"], 0),
                                     _tiebreak(key, a["id"])))
