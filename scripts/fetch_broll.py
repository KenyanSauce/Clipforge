"""Download free Pexels stock B-roll: PEXELS_API_KEY=... python scripts/fetch_broll.py city crowd money"""
import os, sys
from pathlib import Path
import requests

out = Path(__file__).resolve().parent.parent / "assets" / "broll"
out.mkdir(parents=True, exist_ok=True)
for q in sys.argv[1:] or ["city night", "microphone studio", "crowd", "money"]:
    r = requests.get("https://api.pexels.com/videos/search", params={"query": q, "per_page": 3},
                     headers={"Authorization": os.environ["PEXELS_API_KEY"]}, timeout=30)
    r.raise_for_status()
    for v in r.json()["videos"]:
        files = [f for f in v["video_files"] if (f.get("width") or 0) >= 720]
        if files:
            url = min(files, key=lambda f: f["width"])["link"]
            (out / f"{v['id']}.mp4").write_bytes(requests.get(url, timeout=120).content)
            print("saved", v["id"], q)
