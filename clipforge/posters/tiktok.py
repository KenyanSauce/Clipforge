"""TikTok Content Posting API (free developer account).

Needs: TIKTOK_ACCESS_TOKEN (and optionally TIKTOK_REFRESH_TOKEN) from a
developer app with video.publish scope. If no token is set, this poster
is skipped with a clear message instead of crashing the run.
"""
import os

import requests

from ..creds import get

API = "https://open.tiktokapis.com/v2/post/publish/video/init/"


def post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    """Upload with one account's token (`account` = resolved creds dict)."""
    tok = (account or {}).get("TIKTOK_ACCESS_TOKEN") or get("TIKTOK_ACCESS_TOKEN")
    if not tok:
        return "skip(no TIKTOK_ACCESS_TOKEN)"

    init = requests.post(
        API + "?fields=publish_id",
        json={
            "post_info": {"title": caption[:2000], "privacy_level": "PUBLIC_TO_SELF_OR_EVERYONE"},
            "source_info": {"source": "FILE_UPLOAD", "video_size": os.path.getsize(video_path),
                            "chunk_size": os.path.getsize(video_path),
                            "total_chunk_count": 1},
        },
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        timeout=30,
    )
    init.raise_for_status()
    data = init.json()["data"]
    upload_url = data.get("upload_url")
    publish_id = data.get("publish_id")
    if not upload_url:
        return f"fail(init response missing upload_url: {data})"

    with open(video_path, "rb") as f:
        up = requests.put(
            upload_url,
            data=f.read(),
            headers={"Content-Type": "video/mp4", "Content-Length": str(os.path.getsize(video_path))},
            timeout=600,
        )
    if up.status_code >= 300:
        return f"fail(upload HTTP {up.status_code}: {up.text[:200]})"
    return f"ok({publish_id})"
