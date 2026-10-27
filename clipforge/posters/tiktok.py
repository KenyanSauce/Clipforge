"""TikTok Content Posting API (free developer account).

Needs: TIKTOK_ACCESS_TOKEN, plus TIKTOK_REFRESH_TOKEN + TIKTOK_CLIENT_KEY +
TIKTOK_CLIENT_SECRET if the token should renew itself every 24 h. If no token is
set this poster is skipped with a clear message instead of crashing the run.

Two API rules are easy to get wrong, and getting either one wrong makes every
post fail while looking like a network problem:

- `privacy_level` must be one of the values *this account* offers right now, so
  we ask /publish/creator_info/query/ first instead of guessing. The list is not
  the same for every account (a private account offers only SELF_ONLY).
- An unaudited app may only post privately. TikTok answers 403
  `unaudited_client_can_only_post_to_private_accounts`; that is returned as an
  actionable failure, not a bare HTTP error.
"""
import os

import requests

from ..creds import get

API = "https://open.tiktokapis.com/v2/post/publish/video/init/"
CREATOR_INFO = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"

# Most public first: pick the widest option the account actually offers.
PREFERRED = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR",
             "SELF_ONLY")


def _error(payload: dict | None) -> tuple[str, str]:
    err = (payload or {}).get("error") or {}
    return (err.get("code") or "").strip(), (err.get("message") or "").strip()


def _privacy_options(tok: str) -> list[str]:
    """Privacy levels this account offers. Empty means "could not ask"."""
    try:
        r = requests.post(CREATOR_INFO, headers={"Authorization": f"Bearer {tok}"},
                          timeout=30)
        data = r.json()
    except Exception:
        return []
    code, _ = _error(data)
    if code not in ("", "ok"):
        return []
    return [str(x) for x in ((data.get("data") or {}).get("privacy_level_options") or [])]


def _pick(options: list[str]) -> str:
    for level in PREFERRED:
        if level in options:
            return level
    return options[0] if options else "PUBLIC_TO_EVERYONE"


def postability(access_token: str) -> dict:
    """What this app + account may post right now, straight from TikTok.

    Asked at connect time so the dashboard can say which level the posts will
    carry — and warn while the account is still being set up, rather than
    burning a clip on a `privacy_level_option_mismatch`. `public` is None when
    TikTok could not be reached, so nothing is guessed.
    """
    try:
        options = _privacy_options(access_token) if access_token else []
    except Exception:  # a probe must never sink a connection that just worked
        options = []
    return {
        "privacy_options": options,
        "privacy_level": _pick(options) if options else "",
        "public": any(o != "SELF_ONLY" for o in options) if options else None,
    }


def post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    """Upload with one account's token (`account` = resolved creds dict)."""
    tok = (account or {}).get("TIKTOK_ACCESS_TOKEN") or get("TIKTOK_ACCESS_TOKEN")
    if not tok:
        return "skip(no TIKTOK_ACCESS_TOKEN)"

    size = os.path.getsize(video_path)
    if not size:
        return "fail(tiktok: the clip file is empty)"

    options = _privacy_options(tok)
    level = _pick(options)
    init = requests.post(
        API + "?fields=publish_id,upload_url",
        json={
            "post_info": {"title": caption[:2200], "privacy_level": level},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                            "chunk_size": size, "total_chunk_count": 1},
        },
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/json; charset=UTF-8"},
        timeout=60,
    )
    try:
        data = init.json()
    except ValueError:
        data = {}
    code, msg = _error(data)

    if code == "unaudited_client_can_only_post_to_private_accounts":
        return ("fail(tiktok: this app has not passed TikTok's content-posting audit, "
                "so it may only post privately — apply for the audit to post publicly)")
    if code == "privacy_level_option_mismatch":
        offered = ", ".join(options) if options else "unknown"
        return f"fail(tiktok rejected privacy_level {level}; account offers: {offered})"
    if code == "access_token_invalid":
        return "fail(tiktok: access token expired or revoked — reconnect the account)"
    if code == "scope_not_authorized":
        return "fail(tiktok: this token was not granted the video.publish scope)"
    if init.status_code >= 300 or code not in ("", "ok"):
        detail = ": ".join(x for x in (code, msg) if x) or "no error body"
        return f"fail(tiktok init HTTP {init.status_code}: {detail})"

    body = data.get("data") or {}
    upload_url = body.get("upload_url")
    publish_id = body.get("publish_id")
    if not upload_url:
        return f"fail(tiktok init response missing upload_url: {body})"

    with open(video_path, "rb") as f:
        up = requests.put(
            upload_url,
            data=f.read(),
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(size),
                # one whole-file chunk; TikTok requires the range, not just length
                "Content-Range": f"bytes 0-{size - 1}/{size}",
            },
            timeout=600,
        )
    if up.status_code >= 300:
        return f"fail(tiktok upload HTTP {up.status_code}: {up.text[:200]})"
    return f"ok({publish_id})"
