"""YouTube Shorts upload via the free YouTube Data API (OAuth desktop flow).

Needs: GOOGLE_CLIENT_SECRETS_FILE (default `secrets/client_secret.json`) and a
one-time OAuth token produced by `python main.py youtube-auth`. Each account
gets its own token file, so several channels can publish different clips.
Quota: 1 upload = 1600 units of the free 10,000/day, so ~6 uploads/day free
(per channel — quota belongs to the Google Cloud project, so accounts share it).
"""
import os
from pathlib import Path

CLIENT_SECRETS = os.environ.get("GOOGLE_CLIENT_SECRETS_FILE", "secrets/client_secret.json")
TOKEN_FILE = os.environ.get("YOUTUBE_TOKEN_FILE", "secrets/token_youtube.json")

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]  # read = stats back


def _creds(token_file: str | None = None):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow

    token_path = Path(token_file or TOKEN_FILE)
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS, SCOPES)
        creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json())
        try:
            os.chmod(token_path, 0o600)
        except OSError:
            pass
    return creds


def _service(token_file: str | None = None):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=_creds(token_file))


def post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    if not Path(CLIENT_SECRETS).exists():
        return "skip(no GOOGLE_CLIENT_SECRETS_FILE)"
    from googleapiclient.http import MediaFileUpload

    token_file = (account or {}).get("YOUTUBE_TOKEN_FILE") or TOKEN_FILE
    body = {
        "snippet": {"title": (caption or "clip")[:90], "description": caption[:180],
                    "tags": ["shorts"], "categoryId": "22"},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video_path, chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/mp4")
    req = _service(token_file).videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        try:
            resp = req.next_chunk()
        except Exception as e:
            return f"fail(upload: {e})"
    return f"ok(https://youtu.be/{resp['id']})"
