"""YouTube Shorts upload via the free YouTube Data API (OAuth desktop flow).

Needs: GOOGLE_CLIENT_SECRETS_FILE (default `secrets/client_secret.json`) and a
one-time OAuth token produced by `python main.py youtube-auth`. Each account
gets its own token file, so several channels can publish different clips.
Quota: 1 upload = 1600 units of the free 10,000/day, so ~6 uploads/day free
(per channel — quota belongs to the Google Cloud project, so accounts share it).
"""
import os
import re
from pathlib import Path

from .. import creds

CLIENT_SECRETS = os.environ.get("GOOGLE_CLIENT_SECRETS_FILE", "secrets/client_secret.json")
TOKEN_FILE = os.environ.get("YOUTUBE_TOKEN_FILE", "secrets/token_youtube.json")


def _client_secrets_path() -> Path:
    """The pasted client_secret.json, anchored like the dashboard saves it."""
    return creds.project_path(CLIENT_SECRETS)


def _token_path(token_file: str | None = None) -> Path:
    return creds.project_path(token_file or TOKEN_FILE)

# force-ssl is the management scope: upload, read stats, and delete a video.
# Without it a duplicate upload cannot be cleaned up through the API at all.
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/youtube.force-ssl"]  # read = stats back


def _creds(token_file: str | None = None, force: bool = False):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow

    token_path = _token_path(token_file)
    creds = None
    if token_path.exists() and not force:
        # Refresh with the scopes this token was actually granted. Google
        # rejects a refresh whose scope list differs from the consent
        # (invalid_scope), so widening SCOPES for a re-auth must never break a
        # token that is still working.
        try:
            import json as _json
            granted = _json.loads(token_path.read_text()).get("scopes") or SCOPES
        except (OSError, ValueError):
            granted = SCOPES
        creds = Credentials.from_authorized_user_file(str(token_path), granted)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if force or not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(str(_client_secrets_path()), SCOPES)
        creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json())
        try:
            os.chmod(token_path, 0o600)
        except OSError:
            pass
    return creds


def _service(token_file: str | None = None, force: bool = False):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=_creds(token_file, force=force))


PRIVACY = ("public", "unlisted", "private")


def post(video_path: str, caption: str = "", account: dict | None = None,
         opts: dict | None = None) -> str:
    """Upload one clip. `opts["privacy"]` is public (default), unlisted or private.

    `private` is the draft path: the upload lands in your channel's Studio as a
    private video that only you can see, so you review it and publish by hand —
    the safest setting while a channel has no history, and the only way to keep
    an automatic run from going live on its own.
    """
    if not _client_secrets_path().exists():
        return "skip(no GOOGLE_CLIENT_SECRETS_FILE)"
    from googleapiclient.http import MediaFileUpload

    privacy = str((opts or {}).get("privacy") or "public").strip().lower()
    if privacy not in PRIVACY:
        privacy = "public"
    token_file = (account or {}).get("YOUTUBE_TOKEN_FILE") or TOKEN_FILE
    # The caption is a full post (title line, then a tag block). YouTube wants
    # those as three separate fields: the old code reused the whole caption as
    # the title and its first 180 chars as the description, so the AI-written
    # description never reached the video at all.
    raw = str(caption or "clip").strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    title = (lines[0] if lines else "clip")[:100] or "clip"
    found: list[str] = []
    for ln in lines[1:]:
        for tag in re.findall(r"#[A-Za-z0-9_]{2,24}", ln):
            name = tag[1:]
            if name.lower() not in {t.lower() for t in found}:
                found.append(name)
    tags = ["shorts"] + [t for t in found if t.lower() != "shorts"]
    # YouTube caps the tag field at 500 characters; keep order, stay well under.
    kept, size = [], len("shorts")
    for t in tags:
        if t in kept:
            continue
        if size + len(t) + 1 > 480 or len(kept) >= 15:
            break
        kept.append(t)
        size += len(t) + 1
    given = str((opts or {}).get("description") or "").strip()
    if given:
        # Keep non-tag caption lines (the attribution/credit line) below the
        # title too: licensed footage must not lose its credit in the split.
        extras = " ".join(ln for ln in lines[1:]
                          if not ln.lstrip().startswith("#"))[:200]
        tag_line = " ".join("#" + t for t in kept)
        description = "\n\n".join(x for x in (given[:4700], extras, tag_line) if x)
    else:
        description = raw[:180]
    body = {
        "snippet": {"title": title, "description": description[:5000],
                    "tags": kept or ["shorts"], "categoryId": "22"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video_path, chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/mp4")
    req = _service(token_file).videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        try:
            # A resumable upload yields (progress, body); reading it as the body
            # raised after the upload had already landed, so the queue kept the
            # clip and posted it again — duplicates on the channel, and a burned
            # daily upload limit.
            chunk = req.next_chunk()
            _status, resp = chunk if isinstance(chunk, tuple) else (1, chunk)
        except Exception as e:
            return f"fail(upload: {e})"
    if not isinstance(resp, dict) or not resp.get("id"):
        return f"fail(upload: no video id in response: {str(resp)[:200]})"
    url = f"https://youtu.be/{resp['id']}"
    return f"ok({url})" if privacy == "public" else f"ok({url} {privacy})"
