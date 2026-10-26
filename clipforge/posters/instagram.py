"""Instagram Reels + Facebook Page posts via the free Meta Graph API.

Needs: IG_PAGE_ID + IG_PAGE_TOKEN (long-lived token for a creator/business
IG account linked to your Facebook page, or FB_PAGE_ID + FB_PAGE_TOKEN for
Facebook).

Reels API requires the video at a public HTTPS URL. Free workaround:
drop the finished mp4 into any free static host (e.g. a public GitHub
release on your own repo, Cloudflare R2 free tier, or Netlify Drop) and set
IG_PUBLICVideos_BASE_URL; shorter clips from yt-dlp/Pexels sources can also
be posted with their ORIGINAL download URL (source passthrough).
Facebook Page videos can be posted as raw bytes (no hosting needed).
"""
from pathlib import Path

import requests

from ..creds import get

GRAPH = "https://graph.facebook.com/v21.0"


def post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    """Publish a Reel for one IG account (`account` = its resolved creds)."""
    acct = account or {}
    page_id = acct.get("IG_PAGE_ID") or get("IG_PAGE_ID")
    tok = acct.get("IG_PAGE_TOKEN") or get("IG_PAGE_TOKEN")
    if not (page_id and tok):
        return "skip(no IG_PAGE_ID/IG_PAGE_TOKEN)"

    url = get("IG_PUBLIC_VIDEO_URL")
    if not url:
        base = acct.get("IG_PUBLIC_VIDEOS_BASE_URL") or get("IG_PUBLIC_VIDEOS_BASE_URL")
        base_name = Path(video_path).name
        if base and base != "SET_ME":
            url = f"{base.rstrip('/')}/{base_name}"
        else:
            return "skip(no IG_PUBLIC_VIDEO_URL set for this clip)"

    make = requests.post(
        f"{GRAPH}/{page_id}/media",
        data={"media_type": "REELS", "video_url": url, "caption": caption[:2100],
              "share_to_feed": "true"},
        params={"access_token": tok}, timeout=60,
    )
    make.raise_for_status()
    container = make.json()["id"]

    import time
    for _ in range(60):
        st = requests.get(f"{GRAPH}/{container}", params={"fields": "status_code", "access_token": tok}, timeout=30).json()
        sc = st.get("status_code")
        if sc == "FINISHED":
            break
        if sc in ("ERROR", "EXPIRED"):
            return f"fail(container status {st})"
        time.sleep(10)
    else:
        return "fail(container never finished processing)"

    pub = requests.post(f"{GRAPH}/{page_id}/media_publish",
                        data={"creation_id": container}, params={"access_token": tok}, timeout=60)
    return f"ok({pub.json().get('id')})"


def fb_post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    from . import facebook
    return facebook.post(video_path, caption, account)
