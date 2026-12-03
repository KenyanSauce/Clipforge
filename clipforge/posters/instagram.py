"""Instagram Reels + Facebook Page posts via the free Meta Graph API.

Needs: IG_PAGE_ID + IG_PAGE_TOKEN (long-lived token for a creator/business
IG account linked to your Facebook page, or FB_PAGE_ID + FB_PAGE_TOKEN for
Facebook).

Reels API requires the video at a public HTTPS URL, so a clip on your disk has
to be published somewhere first. Three ways, tried in this order:

  1. IG_PUBLIC_VIDEO_URL        one exact URL (passthrough of a source URL)
  2. IG_PUBLIC_VIDEOS_BASE_URL  a base you host yourself (R2, Netlify, a
                                CDN): the clip's filename is appended
  3. GITHUB_HOST_TOKEN +        automatic: clipforge/host.py attaches the mp4
     GITHUB_HOST_REPO           to a release in your own repo and hands back
                                the public URL. Nothing to set up per clip.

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
            # No host configured by hand: publish the clip ourselves instead of
            # skipping the post. Silently falls back to the old skip when the
            # GitHub credentials are not set either.
            from .. import host
            url = host.upload(video_path)
            if not url:
                return ("skip(no public URL for the video: set "
                        "IG_PUBLIC_VIDEOS_BASE_URL, or GITHUB_HOST_TOKEN + "
                        "GITHUB_HOST_REPO to host it automatically)")

    make = requests.post(
        f"{GRAPH}/{page_id}/media",
        data={"media_type": "REELS", "video_url": url, "caption": caption[:2100],
              "share_to_feed": "true"},
        params={"access_token": tok}, timeout=60,
    )
    if make.status_code >= 400:
        # Meta's error text names the real problem (bad URL, unsupported codec,
        # aspect ratio); surfacing it beats an opaque traceback in the log.
        return f"fail(media create HTTP {make.status_code}: {make.text[:300]})"
    container = make.json().get("id")
    if not container:
        return f"fail(media create returned no id: {make.text[:200]})"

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
    if pub.status_code >= 400:
        return f"fail(media publish HTTP {pub.status_code}: {pub.text[:300]})"
    return f"ok({pub.json().get('id')})"


def fb_post(video_path: str, caption: str = "", account: dict | None = None) -> str:
    from . import facebook
    return facebook.post(video_path, caption, account)
