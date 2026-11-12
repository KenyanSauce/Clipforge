"""Keep short-lived access tokens alive so an unattended run does not die.

TikTok access tokens expire after ~24 hours. Without a refresh the poster just
starts returning 401s and every clip quietly piles up in the queue — the classic
"it worked yesterday" failure of an always-on pipeline.

This module remembers when each account's token was last saved or refreshed
(`secrets/token_meta.json`, 0600) and, for accounts that have a refresh token
plus the app's client key/secret, swaps in a new access token automatically
before posting. Everything is best-effort: if a refresh fails the saved token is
still used, so a network blip can never stop a run.
"""
import json
import os
import threading
import time
from pathlib import Path

from . import accounts, creds
from .locking import store_lock

# Access-token lifetime per platform (hours). Only TikTok expires quickly;
# Meta page tokens and YouTube OAuth refresh last weeks/months.
TTL_HOURS = {"tiktok": 24.0, "facebook": 60 * 24.0, "instagram": 60 * 24.0}
REFRESH_AT = 0.8  # refresh once 80% of the lifetime has elapsed
TIKTOK_TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
GRAPH = "https://graph.facebook.com/v21.0"
_LOCK = threading.Lock()


def meta_path() -> Path:
    env = os.environ.get("CLIPFORGE_TOKEN_META")
    return Path(env) if env else creds.store_path().parent / "token_meta.json"


def _load() -> dict:
    p = meta_path()
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write(data: dict) -> None:
    p = meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _id(platform: str, account_id: str | None) -> str:
    return f"{platform}:{account_id or accounts.DEFAULT_ID}"


def mark_saved(platform: str, account_id: str | None) -> None:
    """Called whenever an account's credentials are written: the clock starts."""
    with _LOCK, store_lock(meta_path()):
        data = _load()
        data[_id(platform, account_id)] = {"saved_at": time.time()}
        _write(data)


def saved_at(platform: str, account_id: str | None) -> float | None:
    try:
        return float((_load().get(_id(platform, account_id)) or {}).get("saved_at"))
    except (TypeError, ValueError):
        return None


def age_hours(platform: str, account_id: str | None) -> float | None:
    t = saved_at(platform, account_id)
    return None if t is None else max(0.0, (time.time() - t) / 3600.0)


def _app_keys() -> tuple[str | None, str | None]:
    return creds.get("TIKTOK_CLIENT_KEY"), creds.get("TIKTOK_CLIENT_SECRET")


def _meta_keys() -> tuple[str | None, str | None, str | None]:
    return creds.get("META_APP_ID"), creds.get("META_APP_SECRET"), creds.get("META_USER_TOKEN")


def _token_key(platform: str) -> str:
    return {"facebook": "FB_PAGE_TOKEN", "instagram": "IG_PAGE_TOKEN"}.get(platform, "")


def can_refresh(platform: str, account_id: str | None) -> bool:
    """Do we have everything needed to mint a new access token?"""
    aid = account_id or accounts.DEFAULT_ID
    if platform == "tiktok":
        vals = accounts.resolved("tiktok", {"id": aid})
        ck, cs = _app_keys()
        return bool(vals.get("TIKTOK_REFRESH_TOKEN") and ck and cs)
    if platform in ("facebook", "instagram"):
        vals = accounts.resolved(platform, {"id": aid})
        app_id, app_secret, user_tok = _meta_keys()
        return bool(vals.get(_token_key(platform)) and app_id and app_secret and user_tok)
    return False


def stale(platform: str, account_id: str | None) -> bool:
    """Should this token be refreshed before the next post?"""
    ttl = TTL_HOURS.get(platform)
    if not ttl or not can_refresh(platform, account_id):
        return False
    age = age_hours(platform, account_id)
    return age is None or age >= ttl * REFRESH_AT


def _youtube_health(account_id: str | None) -> dict:
    """YouTube OAuth tokens are files: the file's mtime is when it was saved."""
    path = accounts.token_file_for(account_id or accounts.DEFAULT_ID)
    try:
        age = (max(0.0, (time.time() - path.stat().st_mtime) / 3600.0)
               if path.exists() else None)
    except OSError:
        age = None
    old = age is not None and age >= 30 * 24.0
    return {"can_refresh": False, "stale": False, "old": old,
            "age_h": round(age, 1) if age is not None else None,
            "expires_in_h": None, "expires_in_days": None,
            "ttl_h": None, "unit": "hours"}


def health(platform: str, account_id: str | None) -> dict:
    """Dashboard/doctor view of one account's token."""
    if platform == "youtube":
        return _youtube_health(account_id)
    ttl = TTL_HOURS.get(platform)
    age = age_hours(platform, account_id)
    days = bool(ttl and ttl >= 48)
    return {
        "can_refresh": can_refresh(platform, account_id),
        "stale": stale(platform, account_id),
        "age_h": round(age, 1) if age is not None else None,
        "expires_in_h": (max(0.0, round(ttl - age, 1)) if (ttl and age is not None) else None),
        "expires_in_days": (max(0, int(round((ttl - age) / 24.0))) if (ttl and age is not None) else None),
        "ttl_h": ttl,
        "unit": "days" if days else "hours",
    }


def _http_post(url: str, form: dict, timeout: int = 30) -> dict:
    """One form POST. Isolated so tests can stub the network."""
    import requests
    r = requests.post(url, data=form,
                      headers={"Content-Type": "application/x-www-form-urlencoded"},
                      timeout=timeout)
    r.raise_for_status()
    return r.json()


def _http_get(url: str, params: dict, timeout: int = 30) -> dict:
    """One GET with query params. Isolated so tests can stub the network."""
    import requests
    r = requests.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _refresh_meta(platform: str, account_id: str | None) -> tuple[bool, str]:
    """Renew a Facebook Page / Instagram page token from the app's user token.

    Meta page tokens inherit the lifetime of the user token behind them. The
    flow is: exchange the user token for a long-lived one (60 days, idempotent),
    then read the page tokens from /me/accounts and store the one this account
    needs — Facebook matches on the page id, Instagram on the page whose
    instagram_business_account is this IG account.
    """
    aid = account_id or accounts.DEFAULT_ID
    vals = accounts.resolved(platform, {"id": aid})
    id_key = "FB_PAGE_ID" if platform == "facebook" else "IG_PAGE_ID"
    page_id = vals.get(id_key)
    app_id, app_secret, user_tok = _meta_keys()
    missing = [n for n, v in (("META_APP_ID", app_id), ("META_APP_SECRET", app_secret),
                              ("META_USER_TOKEN", user_tok), (id_key, page_id)) if not v]
    if missing:
        return False, f"cannot refresh — missing {', '.join(missing)}"

    try:
        ext = _http_get(f"{GRAPH}/oauth/access_token", {
            "grant_type": "fb_exchange_token", "client_id": app_id,
            "client_secret": app_secret, "fb_exchange_token": user_tok,
        })
    except Exception as e:
        return False, f"refresh failed: {type(e).__name__}: {e}"
    long_tok = (ext or {}).get("access_token")
    if not long_tok:
        return False, f"exchange rejected: {(ext or {}).get('error', {}).get('message') or 'no access_token'}"
    creds.set_many({"META_USER_TOKEN": long_tok})  # already long-lived next time

    try:
        pages = _http_get(f"{GRAPH}/me/accounts", {
            "access_token": long_tok,
            "fields": "id,name,access_token,instagram_business_account",
        })
    except Exception as e:
        return False, f"refresh failed reading pages: {type(e).__name__}: {e}"

    chosen = None
    for page in (pages or {}).get("data") or []:
        if platform == "facebook" and str(page.get("id")) == str(page_id):
            chosen = page
            break
        ig_ids = [str(x.get("id")) for x in (page.get("instagram_business_account"),)
                  if isinstance(x, dict)]
        if platform == "instagram" and str(page_id) in ig_ids:
            chosen = page
            break
    if not chosen or not chosen.get("access_token"):
        return False, (f"no page token found for {page_id} in this app's /me/accounts "
                       f"— re-authorise and paste the token manually")

    accounts.set_creds(platform, aid, {_token_key(platform): chosen["access_token"]})
    return True, f"page token renewed for {chosen.get('name') or page_id} (~60 days)"


def refresh(platform: str, account_id: str | None = None) -> tuple[bool, str]:
    """Mint a new access token for one account. Returns (ok, message)."""
    if platform in ("facebook", "instagram"):
        return _refresh_meta(platform, account_id)
    if platform != "tiktok":
        return False, f"{platform} tokens renew themselves (OAuth refresh) — nothing to do"
    aid = account_id or accounts.DEFAULT_ID
    vals = accounts.resolved("tiktok", {"id": aid})
    rt = vals.get("TIKTOK_REFRESH_TOKEN")
    ck, cs = _app_keys()
    missing = [n for n, v in (("TIKTOK_REFRESH_TOKEN", rt), ("TIKTOK_CLIENT_KEY", ck),
                              ("TIKTOK_CLIENT_SECRET", cs)) if not v]
    if missing:
        return False, f"cannot refresh — missing {', '.join(missing)}"

    try:
        data = _http_post(TIKTOK_TOKEN_URL, {
            "client_key": ck, "client_secret": cs,
            "grant_type": "refresh_token", "refresh_token": rt,
        })
    except Exception as e:
        return False, f"refresh failed: {type(e).__name__}: {e}"

    token = (data or {}).get("access_token")
    if not token:
        err = (data or {}).get("error_description") or (data or {}).get("error") or "no access_token in response"
        return False, f"refresh rejected: {err}"

    updates = {"TIKTOK_ACCESS_TOKEN": token}
    if data.get("refresh_token"):  # TikTok rotates the refresh token
        updates["TIKTOK_REFRESH_TOKEN"] = data["refresh_token"]
    accounts.set_creds("tiktok", aid, updates)  # also stamps the save time
    hrs = float(data.get("expires_in") or 86400) / 3600.0
    return True, f"new access token (~{hrs:.0f}h)"


def ensure(platform: str, account_id: str | None = None) -> tuple[bool, str]:
    """Refresh only when needed. (True, 'fresh') means nothing had to happen."""
    if not stale(platform, account_id):
        return True, "fresh"
    return refresh(platform, account_id)
