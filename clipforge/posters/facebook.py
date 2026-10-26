import os
from pathlib import Path

import requests

from ..creds import get

GRAPH = "https://graph.facebook.com/v21.0"


def post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    """Free Facebook Page video upload (raw bytes via rupload).

    `account` carries one account's resolved credentials (multi-page setups).
    """
    acct = account or {}
    page_id = acct.get("FB_PAGE_ID") or get("FB_PAGE_ID")
    tok = acct.get("FB_PAGE_TOKEN") or get("FB_PAGE_TOKEN")
    if not (page_id and tok):
        return "skip(no FB_PAGE_ID/FB_PAGE_TOKEN)"

    size = os.path.getsize(video_path)
    start = requests.post(
        f"{GRAPH}/{page_id}/videos",
        data={"upload_phase": "start", "file_size": size},
        params={"access_token": tok}, timeout=60,
    )
    if "upload_session_id" not in start.json():
        return f"fail(fb start {start.status_code}: {start.text[:200]})"
    sid = start.json()["upload_session_id"]

    upload = requests.post(
        f"https://rupload.facebook.com/video-upload/v21.0/{sid}",
        data=Path(video_path).read_bytes(),
        headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)},
        timeout=900,
    )
    if upload.status_code >= 300:
        return f"fail(fb upload {upload.status_code}: {upload.text[:200]})"
    vid = upload.json().get("success", {}).get("video_id", sid)
    return f"ok({vid})"
