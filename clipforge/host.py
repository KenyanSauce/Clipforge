"""Public HTTPS hosting for the one platform that fetches instead of accepting.

Instagram's Reels API does not take an upload: it takes a `video_url` and pulls
the file itself, so a clip sitting on your disk has to be reachable over public
HTTPS first. Until now that was a manual chore — upload the mp4 to some static
host and paste the base URL — and a run with no host configured simply skipped
the post ("skip(no IG_PUBLIC_VIDEO_URL set for this clip)").

This module removes that step by attaching the finished clip to a release in a
GitHub repo you own and handing the poster the asset's public download URL. It
is free, needs no server to run, and uses `requests`, which is already
required. Two credentials configure it:

  GITHUB_HOST_TOKEN   a fine-grained PAT with `Contents: read and write` on
                      that one repo (a classic token needs `repo`)
  GITHUB_HOST_REPO    owner/name, e.g. "yourname/clip-hosting"

The URL is public by definition (that is the point — Meta's servers fetch it),
so point this at a repo you are happy to publish clips from. Older uploads are
pruned automatically: only the newest `keep` assets this module created are
left behind, so a months-long run cannot grow a release into the gigabytes.

Every failure path returns None after one printed line: no token, a rejected
token, a full API, a time-out. The poster then falls back to whatever it did
before, so a missing credential never breaks a run.
"""
import hashlib
import re
import time
from pathlib import Path

import requests

from .creds import get

API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
DEFAULT_TAG = "clips"
DEFAULT_KEEP = 20
PREFIX = "kclips-"          # only assets we created are ever pruned
CHUNK = 512 * 1024          # enough of the file to identify it cheaply


def configured() -> bool:
    """Is auto-hosting available (both credentials present)?"""
    return bool(get("GITHUB_HOST_TOKEN") and get("GITHUB_HOST_REPO"))


def upload(path: str | Path, *, repo: str | None = None, token: str | None = None,
           tag: str = DEFAULT_TAG, keep: int = DEFAULT_KEEP) -> str | None:
    """Public HTTPS URL for `path`, or None when hosting is unavailable.

    Re-uploading the same file is free: an asset with the same name already on
    the release is reused, which is what makes a retried post cheap.
    """
    p = Path(path)
    repo = (repo or get("GITHUB_HOST_REPO") or "").strip()
    token = (token or get("GITHUB_HOST_TOKEN") or "").strip()
    if not (repo and token):
        return None
    if not p.is_file() or p.stat().st_size == 0:
        return None
    if "/" not in repo:
        print(f"[host] GITHUB_HOST_REPO must look like owner/name (got {repo!r})")
        return None

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    try:
        release = _release(session, repo, tag)
        if not release:
            return None
        name = asset_name(p)
        existing = _find_asset(session, repo, release["id"], name)
        if existing:
            return existing.get("browser_download_url") or None
        url = _upload_asset(session, repo, release["id"], p, name)
        if url:
            _prune(session, repo, release["id"], keep)
        return url
    except requests.RequestException as e:
        print(f"[host] could not publish the clip for Instagram: {e}")
        return None
    except (ValueError, KeyError) as e:
        print(f"[host] unexpected answer from GitHub: {e}")
        return None


def asset_name(path: Path) -> str:
    """A stable, publishable filename: content digest + the clip's own stem.

    The digest comes from the first 512 KB plus the size, so the same file
    always maps to the same asset (a retry reuses it) without reading a
    60-second mp4 into memory.
    """
    h = hashlib.sha1()
    with path.open("rb") as f:
        h.update(f.read(CHUNK))
    h.update(str(path.stat().st_size).encode())
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-")[:40] or "clip"
    return f"{PREFIX}{h.hexdigest()[:10]}-{stem}.mp4"


# ------------------------------------------------------------------ internals ---
def _release(session: requests.Session, repo: str, tag: str) -> dict | None:
    """The release for `tag`, created as a (non-draft) prerelease if missing.

    Prerelease keeps the hosting release out of the repo's "latest release"
    badge while still giving every asset a public download URL.
    """
    r = session.get(f"{API}/repos/{repo}/releases/tags/{tag}", timeout=30)
    if r.status_code == 200:
        return r.json()
    if r.status_code not in (404,):
        print(f"[host] cannot read release {tag} on {repo}: HTTP {r.status_code}")
        return None
    made = session.post(f"{API}/repos/{repo}/releases", timeout=60, json={
        "tag_name": tag,
        "name": "KClips video hosting",
        "body": ("Public download URLs for clips Instagram has to fetch. "
                 "Created and pruned automatically by KClips."),
        "draft": False,
        "prerelease": True,
    })
    if made.status_code not in (200, 201):
        print(f"[host] cannot create release {tag} on {repo}: "
              f"HTTP {made.status_code} {made.text[:200]}")
        return None
    return made.json()


def _find_asset(session: requests.Session, repo: str, release_id: int,
                name: str) -> dict | None:
    r = session.get(f"{API}/repos/{repo}/releases/{release_id}/assets",
                    params={"per_page": 100}, timeout=30)
    if r.status_code != 200:
        return None
    for asset in r.json() or []:
        if asset.get("name") == name:
            return asset
    return None


def _upload_asset(session: requests.Session, repo: str, release_id: int,
                  path: Path, name: str) -> str | None:
    with path.open("rb") as fh:
        r = session.post(
            f"{UPLOADS}/repos/{repo}/releases/{release_id}/assets",
            params={"name": name, "label": "KClips clip"},
            data=fh,
            headers={"Content-Type": "video/mp4"},
            timeout=600,
        )
    if r.status_code not in (200, 201):
        print(f"[host] upload rejected: HTTP {r.status_code} {r.text[:200]}")
        return None
    return (r.json() or {}).get("browser_download_url") or None


def _prune(session: requests.Session, repo: str, release_id: int,
           keep: int) -> None:
    """Delete our own oldest assets, keeping the newest `keep`.

    Only `PREFIX`-named assets are touched, so anything you attached to that
    release by hand survives. Pruning is best-effort: a failure here must not
    lose the URL we just got.
    """
    keep = max(1, int(keep or DEFAULT_KEEP))
    try:
        r = session.get(f"{API}/repos/{repo}/releases/{release_id}/assets",
                        params={"per_page": 100}, timeout=30)
        if r.status_code != 200:
            return
        ours = [a for a in (r.json() or [])
                if str(a.get("name", "")).startswith(PREFIX)]
        if len(ours) <= keep:
            return
        ours.sort(key=lambda a: str(a.get("created_at") or ""), reverse=True)
        for asset in ours[keep:]:
            session.delete(f"{API}/repos/{repo}/releases/assets/{asset['id']}",
                           timeout=30)
    except (requests.RequestException, KeyError, TypeError):
        pass


def age_minutes(created_at: str) -> float | None:
    """Age of an asset in minutes, for tests and diagnostics (None if unknown)."""
    for fmt in ("%Y-%m-%dT%H:%M:%SZ",):
        try:
            return (time.time() - time.mktime(
                time.strptime(created_at, fmt))) / 60.0
        except (ValueError, TypeError):
            continue
    return None
