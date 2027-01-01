#!/usr/bin/env python3
"""ClipForge CLI — fetch → edit → post. All free tools, no payments anywhere.

  python main.py once [--limit N] [--no-post]   fetch, edit, post one batch
  python main.py youtube-auth                   one-time YouTube OAuth setup
"""
import argparse as ap
import calendar
import inspect
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from clipforge.config import ai_settings, ensure_dirs, load_config
from clipforge.state import State
from clipforge import (accounts, alerts, discover, housekeeping, learn, publishing,
                       quality, stops, tokens, watchdog, fetch as F, edit as E,
                       subtitles as S, routing)
from clipforge.caption import caption_for
from clipforge import copytools
from clipforge.posters import POSTERS


def _hook_history(st: State) -> tuple[list[str], str | None]:
    """(recently used hook lines, last voice) so new clips vary."""
    mem = st.d.get("_hooks_recent") or {}
    return [t for t in (mem.get("texts") or []) if t], (mem.get("voice") or None)


def _remember_hooks(st: State, texts: list[str], voice: str | None = None) -> None:
    """Record the hook lines/voice just used; keep the last 30 for variety."""
    texts = [t for t in texts if t]
    if not texts:
        return
    used, old_voice = _hook_history(st)
    used.extend(texts)
    st.set_meta("_hooks_recent", texts=used[-30:], voice=voice or old_voice or "")


def cmd_pull(cfg: dict, url: str, max_clips: int | None = None, genre: str = "auto",
             series: str = "", source_name: str = "") -> int:
    """Dashboard 'paste a URL': download that video now, cut highlights from it
    and queue everything for posting — no whitelist needed. Manual sourcing."""
    ensure_dirs(cfg)
    url = (url or "").strip()
    if not url.startswith("http"):
        print("pull: not a URL — paste a video link")
        return 1
    import yt_dlp
    # download into the configured raw dir with a per-video name: a fixed
    # "output/_source.mp4" collides on a second pull and lands outside data_dir
    raw_dir = Path(cfg["_paths"]["raw"])
    raw_dir.mkdir(parents=True, exist_ok=True)
    opts = {"quiet": True, "no_warnings": True,
            "format": "bv*[height<=720]+ba/b[height<=720]/mp4",
            "merge_output_format": "mp4",
            "outtmpl": str(raw_dir / "_pull_%(id)s.%(ext)s"),
            "noplaylist": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        src = ydl.prepare_filename(info)
    except Exception as e:
        print(f"[pull] download failed: {e}")
        return 1
    if not Path(src).exists():
        print(f"[pull] download finished but file missing: {src}")
        return 1
    hcfg = cfg.get("long_video_highlights", {"enabled": True, "max_per_video": 2, "min_score": 0})
    sid = str(info.get("id") or "paste").replace(":", "_")
    title = info.get("title") or url
    srcdir = Path(cfg["_paths"]["out"]) / sid
    from clipforge.highlight import length_from_config, make_highlights
    st = State(cfg["_paths"]["state"])
    recent, _voice = _hook_history(st)
    lo, hi = length_from_config(hcfg)
    outs = make_highlights(src, out_dir=str(srcdir),
                           max_clips=max(1, int(max_clips or hcfg.get("max_per_video", 2))),
                           min_score=hcfg.get("min_score", 0),
                           min_seconds=lo, max_seconds=hi,
                           hook_cfg=cfg.get("hook"), genre=genre,
                           source_title=title,
                           music=cfg.get("edit", {}).get("music"),
                           karaoke_cfg=cfg.get("edit", {}).get("karaoke"),
                           sfx_cfg=cfg.get("edit", {}).get("sfx"),
                           scene_cfg=cfg.get("edit", {}).get("scene_snap"),
                           motion_cfg=cfg.get("edit", {}).get("motion"),
                           understand_cfg=cfg.get("edit", {}).get("understanding"),
                           framing_cfg=cfg.get("edit", {}).get("framing"),
                           look_cfg=cfg.get("edit", {}).get("look"),
                           whisper_cfg=cfg.get("edit", {}).get("whisper"),
                           ai_cfg=ai_settings(cfg),
                           ai_edit_cfg=cfg.get("edit", {}).get("ai_edit"),
                           ai_brief=learn.performance_brief(st),
                           ai_cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"),
                           recent_hooks=recent, hook_weights=learn.hook_weights(st))
    if not outs:
        print("[pull] highlight extraction found nothing cuttable")
        return 1
    _remember_hooks(st, [r.get("hook") for r in outs], (outs[-1].get("voice") if outs else None))
    for i, r in enumerate(outs, 1):
        key = f"yt:{sid}#hl{time.strftime('%H%M%S')}{i:02d}"  # unique, never collides
        st.mark_fetched(key, src)
        st.d[key]["title"] = title
        st.set_meta(key, source_url=url, score=r.get("score"), pasted=True,
                    hook=r.get("hook"), hook_template=r.get("hook_template"),
                    hook_voice=r.get("voice"), ai_copy=r.get("ai_copy"),
                    ai_copy_variants=r.get("ai_copy_variants"),
                    ai_copy_context=r.get("ai_copy_context"), genre=genre,
                    content_type="clip", series=series, source_name=source_name)
        st.mark_edited(key, r["clip"])
        thumb = E.make_thumb(r["clip"])
        if thumb:
            st.set_thumb(key, thumb)
        print(f"[{ts()}] pulled {key} (score={r.get('score')}) -> {r['clip']}")
    print(f"[{ts()}] pull done: {len(outs)} clip(s) queued — see the dashboard")
    return 0


def cmd_recut(cfg: dict, key: str, start: float, dur: float, grade: str = "",
              zoom: bool = True) -> int:
    """Manual edit (dashboard ✂): re-cut a queued clip from its still-on-disk
    source with your own trim + effects, replacing its preview."""
    ensure_dirs(cfg)
    st = State(cfg["_paths"]["state"])
    item = st.d.get(key)
    if not item:
        print(f"recut: unknown clip {key}")
        return 1
    src = item.get("path")
    if not src or not Path(src).exists():
        url = item.get("source_url")
        if url:
            print(f"[recut] source file gone — re-fetching from {url}")
            dl = F.download_youtube_downloadable(cfg, {"type": "yt", "id": key.split("#", 1)[0],
                                                       "url": url, "title": item.get("title", "")})
            if not dl or not Path(dl).exists():
                print("recut: source re-fetch failed")
                return 1
            src = dl
        else:
            print("recut: source file no longer on disk and no source_url — cannot recut")
            return 1
    from clipforge.highlight import cut_clip
    ecfg = cfg.get("edit", {})
    hook_text = None
    h = cfg.get("hook") or {}
    picked: dict = {}
    if h.get("enabled"):
        from clipforge import hook as H
        genre = item.get("genre", "auto")
        recent, _voice = _hook_history(st)
        hook_text = H.make_hook(H.templates_for(h, genre), title=item.get("title") or key,
                                recent=recent, genre=genre,
                                weights=learn.hook_weights(st), record=picked)
        _remember_hooks(st, [hook_text])
    old = Path(item["edited"]) if item.get("edited") else None
    out_name = old.name if old else f"{key.replace(':', '_').replace('#', '_')}_cut.mp4"
    caption = item.get("title") or key
    ok, err = cut_clip(src, start, dur, caption, str(Path(cfg["_paths"]["out"]) / out_name),
                       hook_text=hook_text,
                       retention=(h.get("retention_text") if h.get("enabled") else None),
                       music=ecfg.get("music"),
                       effects={"grade": grade, "zoom": bool(zoom and ecfg.get("punch_zoom", True))})
    if not ok:
        print(f"recut: ffmpeg failed: {err}")
        return 1
    out = str(Path(cfg["_paths"]["out"]) / out_name)
    st.mark_edited(key, out)
    st.set_meta(key, recut_at=time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                recut={"start": start, "dur": dur, "grade": grade, "zoom": bool(zoom)},
                hook=hook_text or item.get("hook"),
                hook_template=picked.get("template") or item.get("hook_template"))
    thumb = E.make_thumb(out)
    if thumb:
        st.set_thumb(key, thumb)
    print(f"[{ts()}] recut {key}: start={start}s dur={dur}s grade={grade or 'none'} -> {out}")
    return 0


def ready_targets(cfg: dict) -> list[str]:
    """Enabled platforms that can actually publish right now (creds saved)."""
    out = []
    for p, pc in (cfg.get("post") or {}).items():
        if not isinstance(pc, dict) or not pc.get("enabled"):
            continue
        try:
            if accounts.usable(p, accounts.accounts(p)):
                out.append(p)
        except Exception:
            continue
    return out


def cmd_alert_test(cfg: dict) -> int:
    """Send one real alert now, so "is the webhook right?" is answered."""
    url = ((cfg.get("alerts") or {}).get("webhook_url") or "").strip()
    if not url:
        print("no alerts.webhook_url set — add one in the dashboard's Alerts card")
        return 1
    st = State(cfg["_paths"]["state"])
    ok = alerts.notify(cfg, st, f"test:{time.time()}", "ClipForge test alert",
                       "If you can read this on your phone, alerts work.", min_interval=0)
    print("alert sent — check your phone" if ok else
          "alert NOT sent — the endpoint refused it (see the line above)")
    return 0 if ok else 1


def cmd_stop(cfg: dict, name: str = "", all_: bool = False) -> int:
    """Stop a registered run from any terminal, dashboard running or not.

    The same registry the dashboard uses, so a run started here and a run
    started from the web UI are both reachable; only a pid listed in the
    registry is ever signalled.
    """
    from clipforge import runlock
    running = runlock.running(cfg)
    if not running:
        print("nothing is running")
        return 1
    if not all_ and not name:
        print("running:")
        for e in running:
            print(f"  {e['name']:<12} pid {e['pid']:<8} "
                  f"{int(max(0, time.time() - e['started']) // 60)}m")
        print("stop one with:  python main.py stop <name>")
        return 0
    targets = running if all_ else [e for e in running if e["name"] == name]
    if not targets:
        names = ", ".join(sorted({e['name'] for e in running}))
        print(f"no running job named {name!r} (running: {names})")
        return 1
    for e in targets:
        if runlock.stop(cfg, e["pid"], grace=8.0):
            stops.note(cfg, e["name"], "stopped by you")
            runlock.log_stop(cfg, e["name"], "stopped by you")
            print(f"stopped {e['name']} (pid {e['pid']})")
        else:
            print(f"{e['name']} (pid {e['pid']}) had already exited")
    return 0


def cmd_healthcheck(cfg: dict, alert: bool = True) -> int:
    """Say whether the dashboard is alive; alert once when it is not.

    Meant for cron or a systemd timer. The dashboard restarts itself under
    systemd, so a single missed beat is normal; the file is only "stale" after
    five minutes, and the alert key is rate limited so a long outage is one
    message, not one every five minutes.
    """
    from clipforge import heartbeat
    info = heartbeat.status(cfg)
    if info["alive"]:
        heartbeat.note_check(cfg, info)
        print(f"dashboard is running (pid {info['pid'] or '?'}, "
              f"last beat {info['age_s']}s ago)")
        return 0
    age = info["age_s"]
    seen = "never seen" if age is None else f"last beat {age // 60}m ago"
    print(f"dashboard is NOT running ({seen}) — auto-pilot, the watchdog "
          "and review approvals are paused")
    if not alert:
        heartbeat.note_check(cfg, info)
        return 1
    url = ((cfg.get("alerts") or {}).get("webhook_url") or "").strip()
    if not url:
        heartbeat.note_check(cfg, info)
        print("no alerts.webhook_url set — this check only prints")
        return 1
    st = State(cfg["_paths"]["state"])
    sent = alerts.notify(
        cfg, st, "dashboard-down", "ClipForge: dashboard is down",
        f"No dashboard heartbeat ({seen}). Auto-pilot and the watchdog are "
        "paused. Start it with `python main.py service install` (or `serve`).")
    heartbeat.note_check(cfg, info, alerted=sent)
    print("alert sent — check your phone" if sent else
          "alert suppressed (already sent in the last 6h, or the endpoint refused it)")
    return 1


def cmd_once(cfg: dict, limit: int, do_post: bool, max_posts: int = 0,
             force: bool = False) -> int:
    from clipforge.locking import run_lock
    lock = run_lock(cfg)
    if not lock.acquire():
        print(f"[{ts()}] another ClipForge run is active — skipping this run")
        return 0
    try:
        return _cmd_once(cfg, limit, do_post, max_posts=max_posts, force=force)
    finally:
        lock.release()


def _cmd_once(cfg: dict, limit: int, do_post: bool, max_posts: int = 0,
              force: bool = False) -> int:
    ensure_dirs(cfg)
    st = State(cfg["_paths"]["state"])
    max_edits = cfg["fetch"]["clips_per_run"]

    # An unattended install can run for months with nobody watching. If no
    # platform can publish, downloading and re-encoding anyway just fills the
    # disk with clips that can never leave, so stay idle until a login exists
    # (`--force` builds the queue anyway, e.g. to prepare while waiting).
    if do_post and not force and not ready_targets(cfg):
        print(f"[{ts()}] no platform can post (no usable credentials) — skipping "
              f"fetch/edit so the queue cannot grow unattended. Connect an account "
              f"in the dashboard, or run with --force to build the queue anyway.")
        watchdog.check(cfg, st)
        return 0

    # 0) self-sourcing: find reusable footage for the configured genres, so a
    # run does not depend on someone pasting a URL every day. Pasting still
    # works (`main.py pull` / the dashboard box) and the whitelist still rules.
    if discover.enabled(cfg):
        found = discover.find(cfg, limit=discover.settings(cfg).get("per_run", 2), state=st)
        if found:
            print(f"[{ts()}] discovered {len(found)} reusable source(s): "
                  + ", ".join(f"{e['genre']} · {e['source_name']}" for e in found))
            cfg = discover.merge(cfg, found)
        else:
            print(f"[{ts()}] discovery is on but found nothing reusable this run")

    # 1) gather candidates that are not in state yet
    cands = (F.fetch_youtube_whitelist(cfg, limit * 2, state=st)
             + F.fetch_stock(cfg, limit * 2))
    cands = [c for c in cands if not st.seen(c["id"])]
    if not cands:
        print(f"[{ts()}] no new candidates; nothing to do")
    edited: list[tuple[str, dict, str]] = []
    hcfg = cfg.get("long_video_highlights", {"enabled": True, "max_per_video": 2, "min_score": 0})
    for c in cands:
        if len(edited) >= max_edits:
            break
        dl = F.download_youtube_downloadable(cfg, c) if c["type"] == "yt" else F.download_stock(cfg, c)
        if not dl or not Path(dl).exists():
            continue
        dur = E.probe_duration(dl)
        genre = c.get("genre", "auto")
        # why this footage is timely (discovery from a trend scan only)
        angle = str(c.get("angle") or "")
        ctype = c.get("content_type") or ("full" if c.get("full_episode") else "clip")
        # everything that decides how a clip is treated and where it can post
        meta = {"content_type": ctype, "genre": genre,
                "series": c.get("series", "") or "",
                "trend_angle": angle,
                "source_name": c.get("source_name", "") or "",
                "routes": dict(c.get("routes") or {})}
        # full movie / whole episode: post the upload as-is, with watermark
        if ctype in ("full", "episode"):
            st.d[c["id"]]["title"] = c.get("title", "")
            st.mark_fetched(c["id"], dl)
            st.set_meta(c["id"], source_url=c.get("url", ""), **meta)
            full_cfg = {**cfg, "edit": {**cfg["edit"], "vertical": False, "punch_zoom": False}}
            out = E.edit_video(full_cfg, dl, Path(dl).stem + "_full.mp4")
            if out:
                st.mark_edited(c["id"], out)
                thumb = E.make_thumb(out)
                if thumb:
                    st.set_thumb(c["id"], thumb)
                edited.append((c["id"], c, out))
                print(f"[{ts()}] full episode queued {c['id']} -> {out}")
            else:
                print(f"[{ts()}] full episode edit failed for {c['id']}")
            continue
        # promo ("coming this Monday") and recap montages: built from the whole
        # runtime, so they need a real film/episode rather than a short clip
        if ctype in ("promo", "recap") and dur >= 30:
            from clipforge import formats
            srcdir = Path(cfg["_paths"]["out"]) / c["id"].replace(":", "_")
            srcdir.mkdir(parents=True, exist_ok=True)
            out = str(srcdir / ("promo.mp4" if ctype == "promo" else "recap.mp4"))
            recent, last_voice = _hook_history(st)
            hook_text, picked, voice = None, {}, None
            hkc = cfg.get("hook") or {}
            if hkc.get("enabled"):
                from clipforge import hook as H
                hook_text = H.make_hook(H.templates_for(hkc, genre), title=c.get("title", ""),
                                        recent=recent, genre=genre,
                                        weights=learn.hook_weights(st), record=picked)
                voice = H.pick_voice(H.voices_for(hkc), last_voice)
                _remember_hooks(st, [hook_text], voice)
            cta = formats.promo_cta(cfg, key=c["id"]) if ctype == "promo" else ""
            fn = formats.make_promo if ctype == "promo" else formats.make_recap
            okf, err = fn(dl, out, title=c.get("title", ""), hook=hook_text or "",
                          voice=voice, **(
                              {"cta": cta} if ctype == "promo" else {}))
            if not okf:
                print(f"[{ts()}] {ctype} render failed for {c['id']}: {err}")
                continue
            st.d.setdefault(c["id"], {})
            st.mark_fetched(c["id"], dl)
            st.d[c["id"]]["title"] = c.get("title", "")
            st.set_meta(c["id"], source_url=c.get("url", ""), **meta, hook=hook_text,
                        hook_template=picked.get("template"), hook_voice=voice,
                        promo_cta=cta or None)
            st.mark_edited(c["id"], out)
            thumb = E.make_thumb(out)
            if thumb:
                st.set_thumb(c["id"], thumb)
            edited.append((c["id"], c, out))
            print(f"[{ts()}] {ctype} queued {c['id']} ({ctype} from {dur:.0f}s source) -> {out}")
            continue
        too_long = dur > cfg["fetch"]["max_source_duration_seconds"]
        if too_long and (not hcfg.get("enabled") or c["type"] != "yt"):
            print(f"[{ts()}] {c['id']} too long for a short ({dur:.0f}s), highlights off -> skipped")
            continue
        if too_long:
            from clipforge.highlight import length_from_config, make_highlights
            srcdir = Path(cfg["_paths"]["out"]) / c["id"].replace(":", "_")
            print(f"[{ts()}] {c['id']} is a long video ({dur:.0f}s) -> extracting top highlights")
            recent, _voice = _hook_history(st)
            lo, hi = length_from_config(hcfg)
            outs = make_highlights(
                dl, out_dir=str(srcdir),
                max_clips=hcfg.get("max_per_video", 2), min_score=hcfg.get("min_score", 0),
                min_seconds=lo, max_seconds=hi,
                hook_cfg=cfg.get("hook"), source_title=c.get("title", ""), genre=genre,
                music=cfg.get("edit", {}).get("music"),
                karaoke_cfg=cfg.get("edit", {}).get("karaoke"),
                           sfx_cfg=cfg.get("edit", {}).get("sfx"),
                           scene_cfg=cfg.get("edit", {}).get("scene_snap"),
                           motion_cfg=cfg.get("edit", {}).get("motion"),
                           understand_cfg=cfg.get("edit", {}).get("understanding"),
                           framing_cfg=cfg.get("edit", {}).get("framing"),
                           look_cfg=cfg.get("edit", {}).get("look"),
                           whisper_cfg=cfg.get("edit", {}).get("whisper"),
                           ai_cfg=ai_settings(cfg),
                           ai_edit_cfg=cfg.get("edit", {}).get("ai_edit"),
                           ai_brief=learn.performance_brief(st),
                           ai_cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"),
                recent_hooks=recent, hook_weights=learn.hook_weights(st),
                trend_angle=angle)
            _remember_hooks(st, [r.get("hook") for r in outs],
                            (outs[-1].get("voice") if outs else None))
            st.mark_fetched(c["id"], dl)  # remember source as processed
            st.set_meta(c["id"], source_url=c.get("url", ""))
            st.d[c["id"]]["title"] = c.get("title", "")
            for i, r in enumerate(outs, 1):
                key = f"{c['id']}#hl{i:02d}"
                st.mark_fetched(key, dl)
                st.d[key]["title"] = c.get("title", "")
                st.set_meta(key, source_url=c.get("url", ""), score=r.get("score"),
                            hook=r.get("hook"), hook_template=r.get("hook_template"),
                            hook_voice=r.get("voice"), ai_copy=r.get("ai_copy"),
                            ai_copy_variants=r.get("ai_copy_variants"),
                            ai_copy_context=r.get("ai_copy_context"), **meta)
                st.mark_edited(key, r["clip"])
                thumb = E.make_thumb(r["clip"])
                if thumb:
                    st.set_thumb(key, thumb)
                edited.append((key, c, r["clip"]))
                print(f"[{ts()}] queued highlight {key} (score={r['score']}) -> {r['clip']}")
            continue
        if dur and dur < cfg["fetch"]["min_source_duration_seconds"]:
            print(f"[{ts()}] {c['id']} too short ({dur:.0f}s) -> skipped")
            continue
        st.d[c["id"]]["title"] = c.get("title", "")
        st.mark_fetched(c["id"], dl)
        st.set_meta(c["id"], source_url=c.get("url", ""), **meta)
        srt = S.transcribe_to_srt(dl) if cfg["edit"]["subtitles"]["enabled"] else None
        ai_cfg = ai_settings(cfg)
        ai_edit_cfg = cfg.get("edit", {}).get("ai_edit") or {}
        edit_sents = S.read_srt_segments(srt) if srt else []
        ai_plan = None
        if ai_edit_cfg.get("enabled") and edit_sents:
            from clipforge import director
            ai_plan = director.plan(
                ai_cfg, [s["text"] for s in edit_sents],
                title=c.get("title", ""), genre=genre,
                cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"))
        caption_text = ((ai_plan or {}).get("caption") or
                        (edit_sents[0]["text"] if edit_sents else c.get("title", "")))
        copy_sents = edit_sents
        hook_text, vo_path = None, None
        picked: dict = {}
        hook_voice = None
        hkc = cfg.get("hook", {})
        if hkc.get("enabled"):
            from clipforge import hook as H
            recent, last_voice = _hook_history(st)
            if ai_plan and ai_plan.get("hook"):
                hook_text = ai_plan["hook"]
                picked = {"template": "ai", "text": hook_text}
            else:
                hook_text = H.make_hook(H.templates_for(hkc, genre), title=c.get("title", ""),
                                        recent=recent, genre=genre,
                                        weights=learn.hook_weights(st), record=picked)
            voice = H.pick_voice(H.voices_for(hkc), last_voice)
            hook_voice = voice
            vo_file = Path(dl).with_suffix(".hookvo.mp3")
            vo_path = H.synth(hook_text, str(vo_file), voice)
            if not vo_path:
                vo_file.unlink(missing_ok=True)
            _remember_hooks(st, [hook_text], voice)
        out_name = Path(dl).stem + "_edited.mp4"
        out = None
        if ai_plan and edit_sents:
            from clipforge.highlight import ai_keep_sentences, cut_clip
            copy_sents = ai_keep_sentences(
                edit_sents, ai_plan.get("keep") or [],
                min_span=min(10.0, max(5.0, dur * 0.9)))
            ok, err = cut_clip(
                dl, 0.0, dur, caption_text,
                str(Path(cfg["_paths"]["out"]) / out_name),
                hook_text=hook_text, vo_path=vo_path,
                retention=hkc.get("retention_text"),
                music=cfg.get("edit", {}).get("music"),
                kinetic={"speech": [(s["start"], s["end"]) for s in copy_sents],
                         "offset": 0.0},
                effects={"grade": cfg.get("edit", {}).get("grade", ""),
                         "zoom": bool(cfg.get("edit", {}).get("punch_zoom", True))})
            if ok:
                out = str(Path(cfg["_paths"]["out"]) / out_name)
            else:
                print(f"[{ts()}] short AI edit failed: {err}; using the normal edit")
                ai_plan = None
                copy_sents = edit_sents
        if out is None:
            out = E.edit_video(cfg, dl, out_name, srt=srt, hook_text=hook_text,
                               vo_path=vo_path, retention=hkc.get("retention_text"))
        try:
            Path(dl).with_suffix(".hookvo.mp3").unlink(missing_ok=True)
        except OSError:
            pass
        if out:
            # Reuse the caption transcript for copy; no second Whisper pass.
            transcript = (" ".join(s["text"] for s in copy_sents)
                          if copy_sents else (S.read_srt_text(srt) if srt else ""))[:1600]
            ai_copy_variants = []
            if ai_cfg.get("copy_enabled") and transcript:
                from clipforge import copywriter
                ai_copy_variants = copywriter.write_variants(
                    ai_cfg, transcript, title=c.get("title", ""), genre=genre,
                    cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"),
                    count=int(ai_cfg.get("copy_variants") or 1), angle=angle)
            ai_copy = ai_copy_variants[0] if ai_copy_variants else None
            st.mark_edited(c["id"], out)
            extra: dict = {}
            if ai_copy:
                extra.update(ai_copy=ai_copy, ai_copy_variants=ai_copy_variants,
                             ai_copy_context=transcript)
            if ai_plan:
                extra["ai_edit"] = ai_plan
            if hook_text:
                extra.update(hook=hook_text, hook_template=picked.get("template"),
                             hook_voice=hook_voice)
            if extra:
                st.set_meta(c["id"], **extra)
            thumb = E.make_thumb(out)
            if thumb:
                st.set_thumb(c["id"], thumb)
            edited.append((c["id"], c, out))
            print(f"[{ts()}] edited {c['id']} -> {out}")

    # 2) post everything with an edit still pending for enabled platforms
    targets = [p for p, pc in cfg["post"].items() if isinstance(pc, dict) and pc.get("enabled")]
    pending = st.pending_posts(targets)
    if not do_post:
        print(f"[{ts()}] edit pass done; posting disabled (--no-post). Run without --no-post to publish.")
        _post_results(cfg, st, targets)  # still refresh metrics on every run
        return 0
    _post_pending(cfg, st, targets, max_posts=max_posts)
    _post_results(cfg, st, targets)

    # 3) retention sweep: fully-posted videos stay previewable for
    #    storage.keep_hours, then their files are deleted (state+metrics keep)
    from clipforge.state import sweep_retention
    removed = sweep_retention(cfg, st, targets)
    if removed:
        print(f"[{ts()}] retention sweep: removed {removed} file(s) past the preview window")
    # 4) month-scale housekeeping: dead source downloads + bulky dead fields
    hk = housekeeping.run(cfg, st, targets)
    if hk["raw_removed"] or hk["compacted"] or hk["partial_removed"]:
        print(f"[{ts()}] housekeeping: {hk['raw_removed']} raw file(s) removed "
              f"({hk['mb_freed']} MB), {hk['partial_removed']} abandoned .part file(s) "
              f"({hk['partial_mb']} MB), {hk['compacted']} state field(s) compacted")
    # 5) watchdog: a queue that stopped moving, a full disk, an expiring token
    watchdog.check(cfg, st, targets)
    return 0


def _last_post_epoch(st: State) -> float | None:
    """Epoch seconds of the newest successful post stamp (stored as UTC)."""
    stamps = []
    for v in st.d.values():
        for s in (v.get("posted_at") or {}).values():
            try:
                stamps.append(calendar.timegm(time.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ")))
            except (ValueError, TypeError):
                continue
    return max(stamps) if stamps else None


def _post_pending(cfg: dict, st: State, targets: list[str], pacing: bool = True,
                  max_posts: int = 0) -> None:
    """One posting pass, guarded by a cross-process lock.

    Automatic runs (scheduled `once`, CI) respect release pacing so they do not
    dump every pending clip at once; manual "Post approved now" skips pacing.
    """
    from clipforge.locking import posting_lock
    lock = posting_lock(cfg)
    if not lock.acquire():
        print(f"[{ts()}] another posting run is active — skipping this pass")
        return
    try:
        _post_batch(cfg, st, targets, pacing=pacing, hard_cap=max_posts)
    finally:
        lock.release()


def _posted_today_by_account(st: State) -> dict[str, dict[str, int]]:
    """{platform: {account_id: posts today}}, from what actually published."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    out: dict[str, dict[str, int]] = {}
    for v in st.d.values():
        who = v.get("posted_account") or {}
        for plat, stamp in (v.get("posted_at") or {}).items():
            if not str(stamp).startswith(today):
                continue
            aid = who.get(plat) or accounts.DEFAULT_ID
            per = out.setdefault(plat, {})
            per[aid] = per.get(aid, 0) + 1
    return out


def _posted_today(st: State) -> dict[str, int]:
    """Successful posts per platform since 00:00 UTC (stamps are UTC)."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    out: dict[str, int] = {}
    for v in st.d.values():
        for plat, stamp in (v.get("posted_at") or {}).items():
            if str(stamp).startswith(today):
                out[plat] = out.get(plat, 0) + 1
    return out


def publish_opts(cfg: dict, platform: str) -> dict:
    """Per-platform options a poster understands (today: YouTube visibility)."""
    if platform != "youtube":
        return {}
    pc = (cfg.get("post") or {}).get("youtube") or {}
    privacy = str(pc.get("privacy") or "public").strip().lower()
    if privacy not in ("public", "unlisted", "private"):
        privacy = "public"
    return {"privacy": privacy}


def _post_one(platform: str, path: str, caption: str, acct: dict, cfg: dict,
              description: str = "") -> str:
    """Call a poster, passing `opts` only to the ones that accept it."""
    poster = POSTERS[platform]
    try:
        params = inspect.signature(poster.post).parameters
    except (TypeError, ValueError):
        params = {}
    if "opts" in params:
        opts = publish_opts(cfg, platform)
        if description:            # YouTube uses the real description, not the caption
            opts["description"] = description
        return poster.post(path, caption, acct, opts=opts)
    return poster.post(path, caption, acct)


def _gate_titles(item: dict) -> str:
    """Every title this clip can publish: source, AI variants, localized, overrides.

    The gate used to see only `item["title"]`, so an AI-generated title with a
    blocklisted word could ship unchecked. Joining them lets one blocklist scan
    cover whichever variant a platform ends up choosing.
    """
    out = [str(item.get("title") or "")]
    for row in copytools.variants(item):
        if not isinstance(row, dict):
            continue
        out.append(str(row.get("title") or ""))
        loc = row.get("localized")
        if isinstance(loc, dict):
            out.append(str(loc.get("title") or ""))
    overrides = item.get("ai_copy_platform") or {}
    if isinstance(overrides, dict):
        for row in overrides.values():
            if isinstance(row, dict):
                out.append(str(row.get("title") or ""))
    return "\n".join(t for t in out if t)[:2000]


def _credit(cfg: dict, item: dict) -> str:
    """Attribution line for licensed footage (caption.credit, e.g. 'via {source}')."""
    src = str(item.get("source_name") or "").strip()
    tpl = str(((cfg.get("caption") or {}).get("credit") or "")).strip()
    if not src or not tpl:
        return ""
    return tpl.replace("{source}", src)[:80]


def _default_account_cap(post_cfg: dict, platform: str) -> int:
    """Default posts/day for each account of a platform (0 = uncapped).

    An individual account can override this with its own max_per_day in the
    dashboard; this is only the fallback.
    """
    pc = post_cfg.get(platform)
    if not isinstance(pc, dict):
        return 0
    try:
        return max(0, int(pc.get("max_per_day", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _post_batch(cfg: dict, st: State, targets: list[str], pacing: bool = True,
                hard_cap: int = 0) -> None:
    """Post pending items (approve-gated in manual publishing mode), remembering
    the platform link/ID of every success so metrics can track results later."""
    hold = publishing.requires_approval(cfg)
    pending = st.pending_posts(targets, require_approved=hold)
    # A source can pin its clips to one site/account. Clips whose pinned site is
    # switched off stay queued (turning it back on releases them) instead of
    # being posted somewhere the source never allowed.
    dest_pending, held_route = [], 0
    for key, item in pending:
        if routing.routes(cfg, item, targets):
            dest_pending.append((key, item))
        else:
            held_route += 1
    pending = dest_pending
    if pending and publishing.gate_off_fallback(cfg):
        print(f"[{ts()}] publishing: {publishing.summary(cfg)}"
              " — turn quality.enabled back on to publish automatically")
    # optional review window: in automatic mode a fresh clip hands you a few
    # minutes to look at it before it goes out on its own (post.auto_review)
    in_review = 0
    if not hold and pending:
        waiting = []
        for key, item in pending:
            left = publishing.review_left(cfg, item)
            if left > 0:
                in_review += 1
            else:
                waiting.append((key, item))
        if in_review:
            mins = int(publishing.review_window_seconds(cfg) // 60)
            print(f"[{ts()}] review window: {in_review} clip(s) still inside the "
                  f"{mins} min window — ✓ one to post it now, or delete it to skip")
        pending = waiting
    post_cfg = cfg["post"]
    # per-account limits: each platform can have several accounts, and a clip
    # only ever goes to ONE of them (state.posted[platform] is a single flag),
    # so accounts publish different clips instead of duplicating the same one.
    default_caps = {p: _default_account_cap(post_cfg, p) for p in targets}
    acct_rows = {p: accounts.accounts(p) for p in targets}
    usable = {p: accounts.usable(p, acct_rows[p]) for p in targets}
    used = _posted_today_by_account(st)

    def _can_publish_now(key: str, item: dict) -> bool:
        """Has at least one platform/account that could take this clip now?"""
        for platform, want in routing.routes(cfg, item, targets).items():
            if st.d[key].get("posted", {}).get(platform):
                continue
            if want:
                acct = next((a for a in usable[platform] if a.get("id") == want), None)
                if acct is None:
                    continue
                cap = accounts.quota(acct, default_caps[platform])
                if cap > 0 and used.get(platform, {}).get(want, 0) >= cap:
                    continue
                return True
            if any(accounts.accepts(a, item) for a in usable[platform]):
                return True
        return False

    # A clip that is only waiting for a platform with no credentials (or one
    # whose quota is full) must not consume today's budget or a release slot:
    # otherwise held TikTok clips silently starve the YouTube ones behind them.
    held_unready = [(k, v) for k, v in pending if not _can_publish_now(k, v)]
    pending = [(k, v) for k, v in pending if _can_publish_now(k, v)]
    if held_unready:
        print(f"[{ts()}] holding {len(held_unready)} clip(s) with no ready destination")
    # release pacing: one slot per spacing window, plus a per-run ceiling
    if pacing:
        spacing = float(post_cfg.get("spacing_minutes", 0) or 0)
        last = _last_post_epoch(st)
        if spacing > 0 and last is not None:
            wait = spacing * 60 - (time.time() - last)
            if wait > 0:
                print(f"[{ts()}] release pacing: next slot in {int(wait // 60) + 1} min — "
                      f"holding {len(pending)} clip(s)")
                return
        max_run = int(post_cfg.get("max_per_run", 0) or 0)
        if max_run > 0 and len(pending) > max_run:
            print(f"[{ts()}] release pacing: posting {max_run} of {len(pending)} clip(s) this run")
            pending = pending[:max_run]
    # daily safety cap across all accounts: your 5–10 posts/day target
    # (post.max_per_day). Per-account caps come from post.<platform>.max_per_day.
    done_by_platform = _posted_today(st)
    done_today = sum(done_by_platform.values())
    max_day = int(post_cfg.get("max_per_day", 8) or 0)
    if max_day > 0:
        budget = max(0, max_day - done_today)
        if len(pending) > budget:
            if budget <= 0:
                print(f"[{ts()}] daily cap {done_today}/{max_day} reached — holding "
                      f"{len(pending)} clip(s) for tomorrow")
            else:  # room for some, not all: say so instead of claiming the cap
                print(f"[{ts()}] daily cap: releasing {budget} of {len(pending)} clip(s) "
                      f"({done_today}/{max_day} already posted today)")
            pending = pending[:budget]
    # caller's hard ceiling (CI, scheduled runs): the last word on volume, so a
    # mis-set config can never dump a whole backlog into one run
    if hard_cap and hard_cap > 0 and len(pending) > hard_cap:
        print(f"[{ts()}] --max-posts {hard_cap}: holding {len(pending) - hard_cap} clip(s)")
        pending = pending[:hard_cap]
    # measured A/B winners per platform, so a proven title stops splitting reach
    copy_perf = learn.copy_variant_report(st)
    # quality gate: hashes of what already went public, so a re-render of an old
    # upload is caught as a duplicate before it is posted a second time
    gate_on = bool(quality.settings(cfg).get("enabled", True))
    published = {k: (v.get("gate") or {}).get("hash") for k, v in st.d.items()
                 if not k.startswith("_") and any((v.get("posted") or {}).values())
                 and (v.get("gate") or {}).get("hash")}
    gated: dict[str, tuple[bool, list[str]]] = {}
    held_by_quota: dict[str, int] = {}
    no_account: dict[str, int] = {}
    unrouted: dict[str, int] = {}
    route_missing: dict[str, int] = {}
    for key, item in pending:
        if gate_on and key not in gated:
            cached = item.get("gate") or {}
            gate_title = _gate_titles(item)
            # the cached verdict is only valid while the file, the titles and
            # the set of already-published clips are unchanged (a new upload can
            # make this clip a duplicate, a regenerated AI title can change it)
            fresh = (cached.get("stamp") == quality.stamp(item["edited"])
                     and cached.get("published") == len(published)
                     and cached.get("title") == gate_title)
            verdict = cached if fresh else None
            if verdict is None:
                verdict = quality.check(item["edited"], gate_title,
                                        cfg, published, key)
                verdict["published"] = len(published)
                verdict["title"] = gate_title
                st.set_meta(key, gate=verdict)
                item = st.d[key]
            gated[key] = (bool(verdict.get("ok")) or bool(item.get("gate_override")),
                          list(verdict.get("reasons") or []))
        gate_ok, reasons = gated.get(key, (True, []))
        if not gate_ok:
            print(f"[{ts()}] quality gate blocked {key}: {', '.join(reasons) or 'failed checks'}"
                  f" — use “Post anyway” in the dashboard to publish it regardless")
            continue
        for platform, want in routing.routes(cfg, item, targets).items():
            if st.d[key].get("posted", {}).get(platform):
                continue
            if want:  # the source named this account: use it or hold the clip
                acct = next((a for a in usable[platform]
                             if a.get("id") == want), None)
                if acct is None:
                    route_missing[platform] = route_missing.get(platform, 0) + 1
                    continue
                cap = accounts.quota(acct, default_caps[platform])
                if cap > 0 and used.get(platform, {}).get(want, 0) >= cap:
                    held_by_quota[platform] = held_by_quota.get(platform, 0) + 1
                    continue
            else:
                acct = accounts.choose(usable[platform], used.get(platform, {}),
                                       key, default_caps[platform], clip=item)
            if acct is None:
                if not usable[platform]:
                    bucket = no_account
                elif not any(accounts.accepts(a, item) for a in usable[platform]):
                    bucket = unrouted  # every account's filters exclude this clip
                else:
                    bucket = held_by_quota
                bucket[platform] = bucket.get(platform, 0) + 1
                continue
            # keep a 24h access token alive instead of discovering it is dead
            # through a 401 halfway through the queue
            fresh, msg = tokens.ensure(platform, acct["id"])
            if msg != "fresh":
                tag = "token refreshed" if fresh else "token refresh failed"
                print(f"[{ts()}] {platform} {tag} for {acct.get('label') or acct['id']}: {msg}")
            # every network gets its own length/tags/CTA instead of one shared line
            ai_copy, variant = copytools.chosen_copy(item, key, platform,
                                                    perf=copy_perf)
            base = str(ai_copy.get("title") or _publish_title(item, key))
            caption = caption_for(platform, base, cfg, key=key, credit=_credit(cfg, item),
                                  genre=str(item.get("genre") or ""),
                                  series=str(item.get("series") or ""),
                                  extra_tags=ai_copy.get("hashtags"),
                                  description=ai_copy.get("description") or "")
            try:
                res = _post_one(platform, item["edited"], caption,
                                accounts.resolved(platform, acct), cfg,
                                description=str(ai_copy.get("description") or ""))
            except Exception as e:
                res = f"fail({e})"
            ok = res.startswith("ok(")
            url = res[3:-1] if ok else ""
            print(f"[{ts()}] {platform} [{acct.get('label') or acct['id']}] {key}: {res}")
            st.set_posted(key, platform, ok, url, account=acct["id"] if ok else None,
                          error="" if ok else res)
            if not ok:  # a silent failure is the only failure that really hurts
                alerts.notify(cfg, st, f"post:{platform}",
                              f"ClipForge: {platform} post failed",
                              f"{key} via {acct.get('label') or acct['id']}:\n{res[:400]}")
            if ok:
                per = used.setdefault(platform, {})
                per[acct["id"]] = per.get(acct["id"], 0) + 1
                if len(copytools.variants(item)) > 1 and variant >= 0:
                    # remember the exact title, not only its index: a later
                    # regeneration must not inherit this run's performance
                    st.set_meta(key, copy_variant={
                        **(st.d[key].get("copy_variant") or {}), platform: variant},
                        copy_variant_title={
                            **(st.d[key].get("copy_variant_title") or {}),
                            platform: str(ai_copy.get("title") or "")})
                h = (st.d[key].get("gate") or {}).get("hash")
                if h:  # later clips in this same pass compare against it
                    published[key] = h
    for platform, n in held_by_quota.items():
        caps = ", ".join(f"{(a.get('label') or a['id'])} "
                         f"{used.get(platform, {}).get(a['id'], 0)}/{accounts.quota(a, default_caps[platform])}"
                         for a in acct_rows[platform] if a.get("enabled", True)) or "—"
        print(f"[{ts()}] {platform} daily limits reached ({caps}) — holding {n} clip(s) until tomorrow")
    for platform, n in no_account.items():
        print(f"[{ts()}] {platform} has no ready account (missing credentials) — "
              f"holding {n} clip(s)")
    for platform, n in unrouted.items():
        kinds = sorted({str(v.get("content_type") or "clip") for _, v in pending})
        print(f"[{ts()}] {platform}: no account accepts these clips ({', '.join(kinds)}) — "
              f"widen an account's filters in the dashboard; holding {n} clip(s)")
    for platform, n in route_missing.items():
        print(f"[{ts()}] {platform}: {n} clip(s) are routed to an account that is "
              f"switched off or missing credentials — holding them")
    if held_route:
        print(f"[{ts()}] {held_route} clip(s) are pinned to a source whose site is "
              f"switched off — turn it on to release them")
    left = sum(1 for _k, v in st.pending_posts(targets)
               if routing.routes(cfg, v, targets))
    if left:
        if hold:
            print(f"[{ts()}] manual publishing: {left} clip(s) still queued for your ✓ in the dashboard")
        elif in_review:
            print(f"[{ts()}] {left} clip(s) queued ({in_review} inside the review window)")
        elif pacing:
            print(f"[{ts()}] {left} clip(s) held for the next release slot")


def _publish_title(item: dict, key: str) -> str:
    """The title a viewer sees: no source paths, no .mp4, one per highlight.

    Local sources keep their archive path as the state title
    ("Dragnet/Season 4/Dragnet (1951) - S04E02.mp4"), which used to publish as
    the literal public title and gave every highlight of an episode the exact
    same name. Use the file name, then number the highlights apart.
    """
    raw = str(item.get("title") or "").strip()
    raw = raw.rsplit("/", 1)[-1]
    raw = re.sub(r"\.(mp4|mkv|webm|mov|m4v)$", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"[\x00-\x1f]+", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip(" ._-")
    if not raw:
        raw = Path(str(item.get("edited") or key)).stem.replace("_", " ").strip() or "clip"
    tag = key.rsplit("#", 1)[-1] if "#" in key else ""
    # highlight keys are `hl01` or `hl<HHMMSS><NN>`: the part is the last two
    # digits, never the timestamp glued in front of them (that published as
    # "Millie (1931) — part 12374403" whenever the AI copy was unavailable)
    num = re.search(r"(\d{2})$", tag)
    if num:
        raw = f"{raw} — part {int(num.group(1))}"
    return raw[:95]


def _post_results(cfg: dict, st: State, targets: list[str]) -> list[dict]:
    """Best-effort metrics refresh after every run (never blocks posting)."""
    try:
        if any((v.get("links") or {}) for v in st.d.values()):
            from clipforge import metrics as M
            return M.collect(cfg, st)
    except Exception as e:
        print(f"[{ts()}] results collection skipped: {e}")
    return []


def cmd_post(cfg: dict) -> int:
    """Post now: everything pending (approved-only in manual publishing mode)."""
    from clipforge.locking import run_lock
    lock = run_lock(cfg)
    if not lock.acquire():
        print(f"[{ts()}] another ClipForge run is active — skipping this post pass")
        return 0
    try:
        return _cmd_post(cfg)
    finally:
        lock.release()


def _cmd_post(cfg: dict) -> int:
    ensure_dirs(cfg)
    st = State(cfg["_paths"]["state"])
    targets = [p for p, pc in cfg["post"].items() if isinstance(pc, dict) and pc.get("enabled")]
    _post_pending(cfg, st, targets, pacing=False)  # explicit user action: no pacing delay
    _post_results(cfg, st, targets)
    return 0


def cmd_results(cfg: dict) -> int:
    """Collect engagement metrics for everything posted so far, print winners."""
    ensure_dirs(cfg)
    st = State(cfg["_paths"]["state"])
    from clipforge import metrics as M
    rows = M.collect(cfg, st)  # always runs, even with nothing posted yet
    if rows:
        st.set_meta("_highlights_winners", at=ts(), top=[r["key"] for r in rows[:5]])
        print(f"winners: " + " | ".join(f"{r['key']} ({r['views']} views)" for r in rows[:5]))
    # close the loop: show which hooks are actually earning views
    ins = learn.summary(st)
    learned = [h for h in ins["hooks"] if h["measured"]]
    if learned:
        print("hook learnings (future clips favour these):")
        for h in learned:
            print(f"  {h['per_day']:>10,.1f} views/day  {h['measured']}/{h['posts']} posts  “{h['sample']}”")
        if not ins["learning"]:
            print("  (needs at least two hooks with data before picks are re-weighted)")
    variants = learn.copy_variant_report(st)
    if variants:
        print("copy A/B (views/day, same clip can use a different variant per platform):")
        for v in variants:
            # print the measured text, not only the index: two variants are
            # only useful if you can tell which title actually earned the views
            title = f"  “{(v.get('sample') or v.get('title') or '')[:52]}”"
            print(f"  variant {v['variant'] + 1} · {v['platform']:<10} "
                  f"{v['per_day']:>10,.1f} views/day  {v['posts']} post(s){title}")
    return 0


def cmd_growth(cfg: dict, as_json: bool = False, days: float = 7,
               refresh: bool = False) -> int:
    """Rank what earned views, show follower growth, say what to cut next."""
    ensure_dirs(cfg)
    st = State(cfg["_paths"]["state"])
    if refresh:
        from clipforge import metrics as M
        M.collect(cfg, st)   # views first, then followers, same as a post run
    from clipforge import growth
    rep = growth.report(cfg, st, days=days)
    if as_json:
        import json
        print(json.dumps(rep, indent=2))
        return 0
    print(growth.render(rep))
    return 0


def cmd_trends(cfg: dict, geo: str = "US", limit: int = 5, per_source: int = 20,
               as_json: bool = False, search: bool = False,
               add: int = 0) -> int:
    """What is trending now (free signals), turned into clip ideas by the model.

    The signals are fetched, not generated: a local model has no idea what
    happened this week, so it only judges the headlines we hand it. When it
    cannot answer, the top signals are shown as the ideas and the reason is
    printed — the command never invents a topic.
    """
    ensure_dirs(cfg)
    from clipforge import trends
    import json
    rep = trends.collect(geo=geo, per_source=per_source, cfg=cfg)
    genres = trends.channel_genres(cfg)
    why: dict = {}
    got = trends.suggest(ai_settings(cfg), rep["signals"], limit=limit,
                         cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"),
                         why=why, genres=genres)
    rep["genres"] = genres
    rep["model"] = why.get("model") or ""
    rep["auto"] = bool(why.get("auto"))
    rep["cached"] = bool(why.get("cached"))
    rep["topics"] = got or trends.fallback(rep["signals"], limit=limit)
    # "new" is relative to the last saved scan, so read it before overwriting.
    rep["topics"] = trends.mark_new(rep["topics"], trends.load(cfg))
    if not got:
        rep["note"] = why.get("error") or "no model answer — showing the raw signals"
    rep["searched"] = bool(search and rep["topics"])
    if rep["searched"]:
        # every idea, because the dashboard shows a reuse cell for every row;
        # the short TTL cache keeps a rescan from repeating the same searches
        rep["reuse"] = trends.check_reuse(
            rep["topics"], cache_path=trends.reuse_cache_path(cfg))
    # One-click "+ source" from the terminal: idea N becomes a repeating
    # ytsearch source, the same entry the dashboard card writes.
    added = None
    if add and rep["topics"]:
        if 1 <= add <= len(rep["topics"]):
            idea = rep["topics"][add - 1]
            query = (idea.get("queries") or [idea.get("topic") or ""])[0]
            added = trends.add_source(cfg, query, idea.get("genre") or "auto")
        else:
            added = {"added": False,
                     "error": f"no idea {add} — this scan has {len(rep['topics'])}"}
        rep["added"] = added
    # Persist so the dashboard shows it and discovery can search these topics
    # for the next few hours. A failed scan is never saved.
    rep["saved"] = trends.save(cfg, rep) if rep["signals"] else False
    if rep["signals"] and not rep["saved"]:
        # A scan the dashboard cannot read is a silent dead end: say so.
        print("[trends] could not save this scan to the data folder — the "
              "dashboard will not show it and discovery will not reuse it",
              file=sys.stderr)
    print(json.dumps(rep, indent=2) if as_json else trends.render(rep))
    if rep["saved"] and not as_json:
        # --json is for scripts: one document, nothing after it.
        print(f"\nDiscovery will also search these topics for the next "
              f"{trends.REPORT_TTL_H:g}h (sources.discover.use_trends).")
    if added and not as_json:
        if added.get("added"):
            print(f"Added {added['url']} as a source (every {added['every']}h) "
                  "— the next run will search it.")
        elif added.get("reason"):
            print(f"Already a source: {added.get('url')}")
        else:
            print(f"[trends] could not add the source: {added.get('error')}",
                  file=sys.stderr)
    if not rep["signals"]:
        return 1
    if added and not added.get("added") and not added.get("reason"):
        return 1
    return 0


def cmd_reclip(cfg: dict, key: str) -> int:
    """Winners loop: re-clip the winning clip's source video (more highlights)."""
    ensure_dirs(cfg)
    st = State(cfg["_paths"]["state"])
    base = key.split("#", 1)[0]
    item = st.d.get(base) or st.d.get(key) or {}
    url = item.get("source_url")
    if not url:
        print(f"no source_url recorded for {base} — cannot re-clip")
        return 1
    print(f"[{ts()}] winners loop: re-fetching {url}")
    # keep the winning clip's own genre so a re-clip of a news or celebrity
    # video gets that pack's hooks, not whichever source happens to be first
    genre = item.get("genre") or ""
    routes = routing.normalize_routes(item.get("routes"),
                                      item.get("route_platform"),
                                      item.get("route_account"))
    # a winner's own routes win; otherwise ask the whitelist entry it came from
    for raw in (cfg.get("sources", {}).get("whitelist") or []):
        entry = raw if isinstance(raw, dict) else {"url": raw}
        if (entry.get("url") or "") != url:
            continue
        genre = genre or entry.get("genre") or "auto"
        if not routes:
            routes = routing.normalize_routes(entry.get("routes"),
                                              entry.get("platform"),
                                              entry.get("account"))
        break
    genre = genre or "auto"
    c = {"type": "yt", "id": base, "url": url, "title": item.get("title", "clip"),
         "genre": genre}
    dl = F.download_youtube_downloadable(cfg, c)
    if not dl or not Path(dl).exists():
        print("download failed")
        return 1
    hcfg = cfg.get("long_video_highlights", {"enabled": True, "max_per_video": 2, "min_score": 0})
    # render into its own folder: a re-clip must never overwrite the file an
    # already-posted clip still points at for its dashboard preview and archive
    srcdir = (Path(cfg["_paths"]["out"]) / base.replace(":", "_")
              / f"reclip_{time.strftime('%H%M%S')}")
    recent, _voice = _hook_history(st)
    from clipforge.highlight import length_from_config
    lo, hi = length_from_config(hcfg)
    outs = __import__("clipforge.highlight", fromlist=["make_highlights"]).make_highlights(
        dl, out_dir=str(srcdir),
        max_clips=hcfg.get("max_per_video", 2) + 1,
        min_score=hcfg.get("min_score", 0),
        min_seconds=lo, max_seconds=hi,
        hook_cfg=cfg.get("hook"), source_title=item.get("title", ""), genre=genre,
        music=cfg.get("edit", {}).get("music"),
        karaoke_cfg=cfg.get("edit", {}).get("karaoke"),
                           sfx_cfg=cfg.get("edit", {}).get("sfx"),
                           scene_cfg=cfg.get("edit", {}).get("scene_snap"),
                           motion_cfg=cfg.get("edit", {}).get("motion"),
                           understand_cfg=cfg.get("edit", {}).get("understanding"),
                           framing_cfg=cfg.get("edit", {}).get("framing"),
                           look_cfg=cfg.get("edit", {}).get("look"),
                           whisper_cfg=cfg.get("edit", {}).get("whisper"),
                           ai_cfg=ai_settings(cfg),
                           ai_edit_cfg=cfg.get("edit", {}).get("ai_edit"),
                           ai_brief=learn.performance_brief(st),
                           ai_cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"),
        recent_hooks=recent, hook_weights=learn.hook_weights(st))
    # Re-clipping re-picks segments, so it can render a picture that is already
    # public. The gate can only ever block that, which leaves an unpostable
    # "duplicate of …" row in Needs attention forever — skip it here instead.
    q = quality.settings(cfg)
    published_hashes: dict[str, str] = {}
    if q.get("enabled", True):
        for k, v in st.d.items():
            if k.startswith("_") or not str(k).startswith(base + "#"):
                continue
            if not any((v.get("posted") or {}).values()):
                continue
            h = (v.get("gate") or {}).get("hash")
            if not h and v.get("edited") and Path(v["edited"]).exists():
                h = quality.frame_hash(v["edited"])
            if h:
                published_hashes[k] = h
    keep = []
    for r in outs:
        h = quality.frame_hash(r["clip"]) if published_hashes else None
        near = (min(((k, quality.distance(h, ph)) for k, ph in published_hashes.items()),
                    key=lambda kv: kv[1], default=None) if h else None)
        if near and near[1] <= int(q.get("duplicate_distance", 6)):
            print(f"[{ts()}] reclip skipped {Path(r['clip']).name} — same picture as "
                  f"already-posted {near[0]}")
            try:
                Path(r["clip"]).unlink()
            except OSError:
                pass
            continue
        keep.append(r)
    if not keep:
        print(f"[{ts()}] reclip found no new highlights in {base} — nothing queued")
        return 0
    _remember_hooks(st, [r.get("hook") for r in keep], keep[-1].get("voice"))
    for i, r in enumerate(keep, 1):
        k2 = f"{base}#hl{time.strftime('%H%M%S')}{i:02d}"  # unique, never collides
        st.d.setdefault(k2, {})
        st.set_meta(k2, source_url=url, title=item.get("title", ""), score=r.get("score"),
                    reclip=True, hook=r.get("hook"), hook_template=r.get("hook_template"),
                    hook_voice=r.get("voice"), ai_copy=r.get("ai_copy"),
                    ai_copy_variants=r.get("ai_copy_variants"),
                    ai_copy_context=r.get("ai_copy_context"), routes=routes)
        st.mark_fetched(k2, dl)
        st.mark_edited(k2, r["clip"])
        thumb = E.make_thumb(r["clip"])
        if thumb:
            st.set_thumb(k2, thumb)
        print(f"[{ts()}] reclip queued {k2} (score={r['score']}) -> {r['clip']}")
    return 0


def cmd_youtube_auth(token_file: str | None = None, force: bool = False) -> int:
    from clipforge.accounts import default_token_file
    from clipforge.posters.youtube import _service
    _service(token_file, force=force)
    print("YouTube OAuth ready — token saved to",
          token_file or default_token_file())
    return 0


def cmd_connect(args) -> int:
    """Browser sign-in for TikTok/Meta. The password stays with the provider."""
    from clipforge import oauth
    redirect = (f"http://127.0.0.1:{args.port}/callback" if args.port else oauth.REDIRECT)
    res = oauth.connect(args.platform, account_id=args.account, page=args.page,
                        open_browser=not args.no_browser, redirect=redirect)
    if not res.get("ok"):
        print(f"connect failed: {res.get('error')}")
        for p in res.get("pages") or []:
            print(f"  page {p.get('id')}  {p.get('name')}")
        return 1
    print(res.get("summary", "connected"))
    if res.get("warn"):
        print(f"  note: {res['warn']}")
    return 0


def ts() -> str:
    return datetime.now().strftime("%H:%M:%S")

def _cgnat_from_ip_output(text: str) -> str | None:
    """Find a 100.64.0.0/10 address — the range Tailscale hands out."""
    for line in text.splitlines():
        m = re.search(r"\binet\s+(100\.(\d{1,3})\.\d{1,3}\.\d{1,3})/", line)
        if m and 64 <= int(m.group(2)) <= 127:
            return m.group(1)
    return None


def _tailscale_ip() -> str | None:
    """This machine's Tailscale address, if it has one.

    Binding the dashboard to that address lets your phone reach it from
    anywhere for free: no port opening, no rented server, and only devices
    signed into your own tailnet can connect.
    """
    exe = shutil.which("tailscale")
    if exe:
        try:
            r = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=10)
            first = (r.stdout or "").strip().splitlines()
            if first and first[0].strip():
                return first[0].strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        r = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return _cgnat_from_ip_output(r.stdout or "")


def _resolve_host(host: str) -> str | None:
    """Expand `--host tailscale` to the tailnet address, explaining a miss."""
    if host not in ("tailscale", "ts"):
        return host
    ip = _tailscale_ip()
    if ip:
        print(f"Binding to the Tailscale address {ip} — reachable from your own devices only.")
        return ip
    print("No Tailscale address found.")
    print("Install Tailscale (free for personal use) on this machine and your phone, sign both in,")
    print("then run this again — or pass --host 0.0.0.0 for your local network only.")
    return None


def _detach_self(cfg: dict) -> int:
    """Start this same command in the background, then return.

    A dashboard started from a terminal dies with the terminal. This re-launches
    the identical command in its own session, detached from the shell, and
    leaves a pid file so you can stop it later. No agent, no service needed.
    """
    argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--detach"]
    data = Path(cfg["_paths"]["data"])
    data.mkdir(parents=True, exist_ok=True)
    log = data / "serve.log"
    with open(log, "ab") as fh:
        proc = subprocess.Popen([sys.executable, *argv], stdout=fh, stderr=fh,
                                stdin=subprocess.DEVNULL, start_new_session=True,
                                cwd=os.getcwd())
    for _ in range(20):  # a port clash must not look like a success
        if proc.poll() is not None:
            print("ClipForge could not start in the background:")
            try:
                tail = [ln for ln in log.read_text().splitlines() if ln.strip()][-6:]
            except OSError:
                tail = []
            print("  " + "\n  ".join(tail) if tail else f"  (nothing in {log} yet)")
            return 1
        time.sleep(0.1)
    (data / "serve.pid").write_text(str(proc.pid))
    print(f"ClipForge is running in the background (pid {proc.pid}).")
    print("You can close this terminal — it keeps running.")
    print(f"Log: {log}")
    print(f"Stop it with: kill {proc.pid}")
    return 0


def _stream_output() -> None:
    """Flush each line even when stdout is not a terminal (dashboard log files).

    The dashboard runs this CLI as a subprocess with stdout redirected to a file,
    where Python block-buffers: a run that prints every few seconds looks frozen
    and the Connect URL does not appear until the process exits. Line buffering
    puts it in the log the moment it happens.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):  # not a real stream (tests, wrappers)
            pass


def main() -> int:
    _stream_output()
    p = ap.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("results", help="collect engagement metrics for posted clips, show winners")
    gr = sub.add_parser("growth", help="what earned views, follower growth, and what to cut next")
    gr.add_argument("--json", action="store_true", help="machine-readable report")
    gr.add_argument("--days", type=float, default=7.0,
                    help="follower-growth window in days (default 7)")
    gr.add_argument("--refresh", action="store_true",
                    help="collect metrics + follower counts first (network)")
    gr.add_argument("--config", default=None)
    td = sub.add_parser("trends", help="what is trending now, and what to clip from it")
    td.add_argument("--geo", default="US",
                    help="region for Google Trends / YouTube's chart (default US)")
    td.add_argument("--limit", type=int, default=5, help="how many clip ideas (default 5)")
    td.add_argument("--signals", type=int, default=20,
                    help="headlines to read per source (default 20)")
    td.add_argument("--json", action="store_true", help="machine-readable report")
    td.add_argument("--search", action="store_true",
                    help="also check how much Creative-Commons footage each idea has "
                         "(one YouTube search per idea)")
    td.add_argument("--add", type=int, default=0, metavar="N",
                    help="also save idea N as a repeating ytsearch source "
                         "(the dashboard's + source, from the terminal)")
    td.add_argument("--config", default=None)
    sp = sub.add_parser("stop", help="stop a running job from this terminal (dashboard or CLI)")
    sp.add_argument("name", nargs="?", default="",
                    help="job name, e.g. once — omit to list what is running")
    sp.add_argument("--all", action="store_true", help="stop every registered run")
    sp.add_argument("--config", default=None)
    hc = sub.add_parser("healthcheck", help="alert when the dashboard heartbeat stops "
                                             "(for cron or a systemd timer)")
    hc.add_argument("--no-alert", action="store_true", help="only report, do not notify")
    hc.add_argument("--config", default=None)
    sub.add_parser("post", help="post pending clips now (approve-gated in manual publishing mode)")
    rp = sub.add_parser("reclip", help="winners loop: cut more highlights from a winning clip's source")
    rp.add_argument("key", help="state key of the winning clip, e.g. yt:abc123#hl01")
    rp.add_argument("--config", default=None)
    once = sub.add_parser("once")
    once.add_argument("--limit", type=int, default=10, help="max candidates scanned per run")
    once.add_argument("--no-post", action="store_true", help="edit only, do not post")
    once.add_argument("--max-posts", type=int, default=0, metavar="N",
                      help="hard ceiling on posts this run (0 = use config)")
    once.add_argument("--force", action="store_true",
                      help="run even when no platform can post (builds the queue)")
    once.add_argument("--config", default=None)
    su = sub.add_parser("pull", help="paste a video URL: download now, cut highlights, queue for posting")
    su.add_argument("url")
    su.add_argument("--max-clips", type=int, default=None)
    su.add_argument("--genre", default="auto",
                    choices=["auto", "movie", "series", "ted", "sitcom", "action",
                             "comedy", "sports", "news", "celebrity"],
                    help="which hook pack to use and which pages may take the clips")
    su.add_argument("--series", default="", help="series label (lets a page target this show)")
    su.add_argument("--source", dest="source_name", default="",
                    help="library/creator the footage came from — credited in the caption")
    su.add_argument("--config", default=None)
    rc = sub.add_parser("recut", help="manual edit (dashboard ✂): re-cut a clip from its source (trim + effects)")
    rc.add_argument("key")
    rc.add_argument("--start", type=float, required=True, help="trim start in seconds")
    rc.add_argument("--dur", type=float, default=45.0, help="length in seconds (default 45)")
    rc.add_argument("--grade", default="", choices=["", "warm", "cool", "pop", "mono", "cinema"])
    rc.add_argument("--no-zoom", action="store_true", help="disable the punch-zoom motion")
    ya = sub.add_parser("youtube-auth", help="authorize one YouTube channel (token per account)")
    ya.add_argument("--token-file", default=None,
                    help="where to save this account's OAuth token (default secrets/token_youtube.json)")
    ya.add_argument("--force", action="store_true",
                    help="renew an existing token: open Google sign-in even if the saved token still works")
    cs = sub.add_parser("check-source", help="will this URL work as a source, and which page feeds on it?")
    cs.add_argument("url")
    cs.add_argument("--genre", default="auto",
                    choices=["auto", "movie", "series", "ted", "sitcom", "action",
                             "comedy", "sports", "news", "celebrity"])
    cs.add_argument("--format", dest="content_type", default="",
                    choices=["", "clip", "promo", "recap", "full", "episode"])
    cs.add_argument("--series", default="", help="series label, e.g. 'Corner Office'")
    cs.add_argument("--source", dest="source_name", default="",
                    help="library/creator it comes from, e.g. Streamex")
    cs.add_argument("--pick", default="", choices=["", "latest", "random"],
                    help="random = a different unseen item each run (back catalogues)")
    cs.add_argument("--config", default=None)
    pl = sub.add_parser("plan", help="preview the next run: routing, caps, poll timing — changes nothing")
    pl.add_argument("--config", default=None)
    dr = sub.add_parser("doctor", help="check system deps + validate all poster credentials")
    dr.add_argument("--measure", action="store_true",
                    help="benchmark transcription speed on this machine first, instead of trusting the spec sheet")
    dr.add_argument("--config", default=None)
    bp = sub.add_parser("bench", help="measure how fast this machine transcribes (saved for doctor's advice)")
    bp.add_argument("--seconds", type=float, default=20.0,
                    help="length of the sample cut from a downloaded source (default 20)")
    bp.add_argument("--models", default="tiny,base,small",
                    help="comma-separated sizes to time (default tiny,base,small)")
    bp.add_argument("--config", default=None)
    stp = sub.add_parser("status", help="queue, runs, disk and auto-pilot in one screen (no network, changes nothing)")
    stp.add_argument("--json", action="store_true", help="machine-readable output for scripts and cron")
    stp.add_argument("--config", default=None)
    md = sub.add_parser("models", help="list the AI models this endpoint serves, and what they can do")
    md.add_argument("--compare", action="store_true",
                    help="run one fixed task with each local model and compare accuracy/speed")
    md.add_argument("--task", choices=["rank", "copy", "edit", "trends", "translate"],
                    default="rank",
                    help="which task to compare (default: ranking)")
    md.add_argument("--config", default=None)
    te = sub.add_parser("edit-trial", help="trial editing branch: edit one video with local tools; never posts")
    te.add_argument("source", nargs="?", help="video file: ClipForge clip, Blender render, MiniMax output, or any local video")
    te.add_argument("--model", default=None,
                    help="auto (default) or an installed local model name for all trial AI tasks")
    te.add_argument("--task-model", action="append", default=[], metavar="TASK=MODEL",
                    help="override one task, e.g. caption=auto or edit_plan=qwen2.5-coder:14b")
    te.add_argument("--platform", default=None,
                    choices=["youtube_shorts", "tiktok", "reels", "youtube_wide"],
                    help="platform template for safe text areas and default style")
    te.add_argument("--style", choices=["clean", "punchy", "cinematic", "warm"], default=None,
                    help="preset look and fallback edit plan (default: platform style)")
    te.add_argument("--size", type=int, choices=[720, 1080], default=None,
                    help="preview height: 720 (default, lighter) or 1080")
    te.add_argument("--max-seconds", type=float, default=None,
                    help="cap the trial length (default 25; 0 = whole clip)")
    te.add_argument("--threads", type=int, default=None,
                    help="FFmpeg threads (default 2, keeps the PC responsive)")
    te.add_argument("--hook", default="", help="own short hook text; skips the caption AI call")
    te.add_argument("--caption", default="", help="own caption text")
    te.add_argument("--notes", default="", help="short facts for the AI (e.g. what the clip shows)")
    te.add_argument("--no-ai", action="store_true", help="skip local AI and use the style preset")
    te.add_argument("--no-text", action="store_true", help="do not draw hook/caption text")
    te.add_argument("--no-transcribe", action="store_true",
                    help="skip local whisper transcription; use cached transcript only")
    te.add_argument("--out-dir", default=None, help="output folder (default data/trial_edit)")
    te.add_argument("--list-models", action="store_true",
                    help="show installed local models, routed picks, and edit tools; changes nothing")
    te.add_argument("--config", default=None)
    tq = sub.add_parser("edit-trial-queue",
                        help="render queued trial previews at low CPU priority; never posts")
    tq.add_argument("--config", default=None)
    ts = sub.add_parser("transcribe", help="re-transcribe one downloaded source with a chosen model")
    ts.add_argument("source", help="downloaded file name (or a local path) to re-hear")
    ts.add_argument("--model", default=None,
                    choices=["tiny", "base", "small", "medium", "large-v3"],
                    help="force this transcript model (default: the source genre's configured pick)")
    ts.add_argument("--genre", default="auto",
                    choices=["auto", "movie", "series", "ted", "sitcom", "action",
                             "comedy", "sports", "news", "celebrity"],
                    help="used only when --model is omitted")
    ts.add_argument("--config", default=None)
    sub.add_parser("config-check")
    hi = sub.add_parser("highlight", help="one video -> best 30-60s clips (no LLM, no keys)")
    hi.add_argument("source", help="YouTube URL or local MP4 path")
    hi.add_argument("--max-clips", type=int, default=5)
    hi.add_argument("--min-score", type=float, default=0.0)
    hi.add_argument("--out-dir", default="output")
    hi.add_argument("--genre", default="auto",
                    choices=["auto", "ted", "sitcom", "action", "news", "celebrity"],
                    help="bias scoring: ted=insight words, sitcom=laughter anchors, action=scene-cut density")
    sv = sub.add_parser("serve", help="glassmorphism dashboard on localhost")
    sv.add_argument("--port", type=int, default=8787)
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--every", type=float, default=None,
                    metavar="HOURS",
                    help="auto-run the pipeline every HOURS (0 = off for this session; omit to use config)")
    sv.add_argument("--config", default=None)
    sv.add_argument("--detach", action="store_true",
                    help="keep running after you close the terminal")
    se = sub.add_parser("service", help="start the dashboard at login and keep it alive "
                                         "(systemd / launchd / Task Scheduler — no agent needed)")
    se.add_argument("action", choices=["install", "uninstall", "status"])
    dt = sub.add_parser("desktop", help="open ClipForge as a desktop window (tray-style app)")
    dt.add_argument("--port", type=int, default=8787)
    dt.add_argument("--install", action="store_true",
                    help="add a menu/launcher entry + icon, then exit")
    dt.add_argument("--config", default=None)
    at = sub.add_parser("alert-test", help="send one alert now to check the webhook")
    at.add_argument("--config", default=None)
    co = sub.add_parser("connect", help="sign in to TikTok / Meta in your browser and save "
                                        "the tokens — no token pasting, no password stored")
    co.add_argument("platform", choices=["tiktok", "instagram", "facebook"])
    co.add_argument("--account", default="", help="account id to save into (default: primary)")
    co.add_argument("--page", default="", help="Facebook page id when this login manages several")
    co.add_argument("--port", type=int, default=0, help="local callback port (default 8790)")
    co.add_argument("--no-browser", action="store_true", help="print the URL instead of opening it")
    co.add_argument("--config", default=None)
    se.add_argument("--port", type=int, default=8787)
    se.add_argument("--host", default="127.0.0.1")
    se.add_argument("--every", type=float, default=0.0, metavar="HOURS",
                    help="also auto-run the pipeline every HOURS")
    tr = sub.add_parser("tray", help="desktop tray app: icon menu + control room")
    tr.add_argument("--port", type=int, default=8787)
    tr.add_argument("--host", default="127.0.0.1")
    tr.add_argument("--every", type=float, default=0.0, metavar="HOURS",
                    help="also auto-run the pipeline every HOURS (0 = off)")
    tr.add_argument("--config", default=None)
    args = p.parse_args()
    # A menu launcher or a desktop shortcut starts us in $HOME. Every path the
    # app owns — config.json, secrets/, data/ — must resolve inside the project
    # or the window would open against an empty install (or crash on a missing
    # config.json). CLI commands keep the caller's cwd so relative arguments
    # like `highlight video.mp4` still mean what you typed.
    if args.cmd in ("desktop", "tray"):
        try:
            os.chdir(Path(__file__).resolve().parent)
        except OSError:
            pass

    cfg = load_config(args.config) if hasattr(args, "config") and args.config else load_config()
    # Long commands announce themselves so the dashboard's auto-stop can see a
    # run started from this terminal too — and stop it, not just its Popen map.
    from clipforge import runlock
    if args.cmd in runlock.WATCHED:
        runlock.register(cfg, args.cmd)
        runlock.watch_self(cfg, args.cmd)   # the limit holds without a dashboard
    if args.cmd == "once":
        return cmd_once(cfg, args.limit, not args.no_post, args.max_posts, args.force)
    if args.cmd == "alert-test":
        return cmd_alert_test(cfg)
    if args.cmd == "stop":
        return cmd_stop(cfg, args.name, args.all)
    if args.cmd == "healthcheck":
        return cmd_healthcheck(cfg, alert=not args.no_alert)
    if args.cmd == "connect":
        return cmd_connect(args)
    if args.cmd == "desktop":
        from clipforge.desktop import install_launcher, run_desktop
        if args.install:
            return install_launcher()
        return run_desktop(cfg, port=args.port,
                           config_path=args.config)
    if args.cmd == "results":
        return cmd_results(cfg)
    if args.cmd == "growth":
        return cmd_growth(cfg, args.json, args.days, args.refresh)
    if args.cmd == "trends":
        return cmd_trends(cfg, args.geo, args.limit, args.signals, args.json,
                          args.search, args.add)
    if args.cmd == "post":
        return cmd_post(cfg)
    if args.cmd == "reclip":
        return cmd_reclip(cfg, args.key)
    if args.cmd == "pull":
        return cmd_pull(cfg, args.url, args.max_clips, args.genre,
                        args.series, args.source_name)
    if args.cmd == "recut":
        return cmd_recut(cfg, args.key, args.start, args.dur, args.grade, not args.no_zoom)
    if args.cmd == "youtube-auth":
        return cmd_youtube_auth(args.token_file, args.force)
    if args.cmd == "check-source":
        from clipforge.sourcecheck import check as check_source
        return check_source(cfg, args.url, args.genre, args.content_type, args.series,
                            args.source_name, args.pick)
    if args.cmd == "plan":
        from clipforge.plan import run as run_plan
        return run_plan(cfg)
    if args.cmd == "doctor":
        from clipforge.doctor import run_doctor
        return run_doctor(measure=getattr(args, "measure", False), config_path=args.config)
    if args.cmd == "bench":
        from clipforge import bench
        models = tuple(m.strip() for m in (args.models or "").split(",") if m.strip())
        rec = bench.measure(cfg, models=models or bench.DEFAULT_MODELS,
                            seconds=args.seconds)
        if rec.get("error"):
            print(f"[bench] {rec['error']}")
            return 1
        print(f"[bench] saved {bench.bench_path(cfg)}")
        return 0
    if args.cmd == "status":
        import json as _json
        from clipforge import status
        summary = status.summarize(cfg)
        print(_json.dumps(summary, indent=2) if args.json else status.render(summary))
        return 0
    if args.cmd == "models":
        from clipforge import scoring
        ai = ai_settings(cfg)
        host = str(ai.get("base_url") or scoring.DEFAULT_BASE)
        cur = str(ai.get("model") or scoring.DEFAULT_MODEL)
        res = scoring.list_models(ai, detail=True)
        rows = res.get("models") or []
        print(f"[models] {host} — configured: {cur}"
              f"{' (local, no key)' if scoring.is_local(ai) else ''}")
        if not rows:
            print(f"[models] none found — {res.get('error') or 'no answer'}")
            return 1
        local = scoring.is_local(ai)
        auto = bool(ai.get("auto_model"))
        if getattr(args, "compare", False):
            task = getattr(args, "task", "rank")
            report = scoring.compare_models(ai, task=task)
            if report.get("error"):
                print(f"[models] compare: {report['error']}")
                return 1
            print(f"[models] comparing local models on {task}"
                  + (f" (moment #{report['expected']} is the intended standout)"
                     if task == "rank" else ""))
            for row in report.get("models") or []:
                if not row.get("ok"):
                    print(f"  {row['model']:<28} {row['seconds']:>5.1f}s  FAILED — {row.get('error')}")
                    continue
                if task == "rank":
                    verdict = "good" if row.get("ok") else "flat/unreliable"
                    top = "  picked the standout" if row.get("expected_top") else ""
                    print(f"  {row['model']:<28} {row['seconds']:>5.1f}s  "
                          f"spread {row['spread']:>3.1f}  top #{row['top']}{top}  {verdict}")
                    print(f"      scores: {', '.join(f'{s:g}' for s in row['scores'])}")
                elif task == "copy":
                    print(f"  {row['model']:<28} {row['seconds']:>5.1f}s  "
                          f"\u201c{row.get('title') or '—'}\u201d  "
                          f"{' '.join(row.get('hashtags') or [])}")
                elif task == "trends":
                    print(f"  {row['model']:<28} {row['seconds']:>5.1f}s  "
                          f"{', '.join(row.get('topics') or []) or '—'}")
                elif task == "translate":
                    print(f"  {row['model']:<28} {row['seconds']:>5.1f}s  "
                          f"“{row.get('title') or '—'}”")
                else:
                    print(f"  {row['model']:<28} {row['seconds']:>5.1f}s  "
                          f"keep {row.get('keep') or []} · “{row.get('caption') or '—'}”")
            for row in report.get("skipped") or []:
                print(f"  {row['model']:<28} skipped — {row['why']}")
            if not report.get("models"):
                print("  no completion, non-thinking local model to compare")
            if report.get("saved"):
                print(f"[models] saved — auto-pick for {task} now prefers the "
                      "winner for 30 days")
            return 0
        picks = scoring.auto_picks(ai, listing=res) if auto and local else {}
        auto_ids = {p.get("model") for p in picks.values() if p.get("model")}
        pinned = {task: str((ai.get("tasks") or {}).get(task) or "").strip()
                  for task in scoring.TASKS}
        pinned = {t: m for t, m in pinned.items() if m and m.lower() not in ("auto", "default")}
        for m in rows:
            bits = []
            if m.get("size"):
                bits.append(f"{m['size'] / 1e9:.1f} GB")
            if m.get("ctx"):
                bits.append(f"{m['ctx'] // 1024}k context")
            if m.get("thinking"):
                bits.append("thinking — poor for ranking")
            if m["id"] in auto_ids:
                mark = ">"
            elif m["id"] in (cur, cur + ":latest"):
                mark = "*"
            elif m["id"] in pinned.values():
                mark = "+"
            else:
                mark = " "
            print(f"  {mark} {m['id']}" + (f"  ({'; '.join(bits)})" if bits else ""))
        if res.get("note"):
            print(f"[models] note: {res['note']}")
        if auto and not local:
            print("[models] auto is ON, but automatic picking applies to a local "
                  "endpoint only — using the configured model")
        for task, p in picks.items():
            label = (scoring.TASKS.get(task) or {}).get("label") or task
            if p.get("model"):
                print(f"[models] auto: {label} -> {p['model']} ({p.get('reason')})")
            else:
                print(f"[models] auto: {label} -> none — {p.get('error')}")
        for task, model in pinned.items():
            label = (scoring.TASKS.get(task) or {}).get("label") or task
            print(f"[models] pinned: {label} -> {model} (ai.tasks.{task})")
        if auto and local:
            missing = [t for t in scoring.TASKS if not scoring._measured(ai, t)]
            if missing:
                print(f"[models] tip: auto-pick has no measured winner yet for "
                      f"{', '.join(missing)} — `models --compare --task TASK` "
                      "measures one task and saves the verdict for 30 days")
        print("[models] * = configured · > = auto pick · + = task pin. "
              "Pick one in the dashboard (AI card) or set ai.model in config.json")
        return 0
    if args.cmd == "edit-trial":
        from clipforge import trial_edit
        if args.list_models:
            return trial_edit.print_inventory(cfg)
        if not args.source:
            print("[trial-edit] give a video file, or use --list-models")
            return 2
        try:
            task_models = trial_edit.parse_task_models(args.task_model)
        except ValueError as e:
            print(f"[trial-edit] {e}")
            return 2
        return trial_edit.run_trial(
            cfg, args.source, style=args.style, platform=args.platform,
            model=args.model, task_models=task_models, size=args.size,
            max_seconds=args.max_seconds, threads=args.threads,
            out_dir=args.out_dir, no_ai=args.no_ai, no_text=args.no_text,
            hook=args.hook, caption=args.caption, notes=args.notes,
            transcribe=not args.no_transcribe)
    if args.cmd == "edit-trial-queue":
        from clipforge import trial_edit
        return trial_edit.process_queue(cfg)
    if args.cmd == "transcribe":
        from clipforge import bench
        from clipforge.highlight import retranscribe
        src = Path(args.source)
        if not src.exists():
            found = bench.find_source(cfg, args.source)
            if found is None:
                print(f"[transcribe] no downloaded source named {Path(args.source).name!r} "
                      f"in {cfg['_paths']['raw']} or {cfg['_paths']['out']}")
                return 1
            src = found
        try:
            res = retranscribe(str(src), args.model,
                               whisper_cfg=(cfg.get("edit") or {}).get("whisper"),
                               genre=args.genre,
                               karaoke_cfg=(cfg.get("edit") or {}).get("karaoke"),
                               out_dir=str(cfg["_paths"]["out"]))
        except Exception as e:
            print(f"[transcribe] {Path(src).name}: {e}")
            return 1
        print(f"[transcribe] {res['source']}: {res['lines']} lines with {res['model']} "
              f"in {res['seconds']:g}s"
              f"{', replaced the previous cache entry' if res['replaced'] else ''}")
        print(f"[transcribe] the next run of this source reuses it — no re-transcription")
        return 0
    if args.cmd == "highlight":
        src = args.source
        if src.startswith("http") and not Path(src).exists():
            import yt_dlp
            opts = {"quiet": True, "no_warnings": True,
                    "format": "bv*[height<=720]+ba/b[height<=720]/mp4",
                    "merge_output_format": "mp4",
                    "outtmpl": "output/_source.%(ext)s", "noplaylist": True}
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(src, download=True)
            src = ydl.prepare_filename(info)
        from clipforge.highlight import length_from_config, make_highlights, print_summary
        lo, hi = length_from_config(cfg.get("long_video_highlights"))
        rows = make_highlights(src, args.out_dir, args.max_clips, args.min_score,
                               min_seconds=lo, max_seconds=hi,
                               hook_cfg=cfg.get("hook"), genre=args.genre,
                               source_title=Path(src).stem,
                               music=cfg.get("edit", {}).get("music"),
                               karaoke_cfg=cfg.get("edit", {}).get("karaoke"),
                               sfx_cfg=cfg.get("edit", {}).get("sfx"),
                               scene_cfg=cfg.get("edit", {}).get("scene_snap"),
                               motion_cfg=cfg.get("edit", {}).get("motion"),
                               understand_cfg=cfg.get("edit", {}).get("understanding"),
                               framing_cfg=cfg.get("edit", {}).get("framing"),
                               look_cfg=cfg.get("edit", {}).get("look"),
                               whisper_cfg=cfg.get("edit", {}).get("whisper"),
                               ai_cfg=ai_settings(cfg),
                               ai_edit_cfg=cfg.get("edit", {}).get("ai_edit"),
                               ai_brief=learn.performance_brief(State(cfg["_paths"]["state"])),
                               ai_cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"))
        print_summary(rows)
        return 0
    if args.cmd == "serve":
        cfg2 = load_config(args.config) if args.config else cfg
        if args.detach:
            return _detach_self(cfg2)
        host = _resolve_host(args.host)
        if host is None:
            return 2
        from clipforge.webui import serve
        serve(cfg2, host=host, port=args.port, every_h=args.every, config_path=args.config)
        return 0
    if args.cmd == "service":
        from clipforge import service
        if args.action == "install":
            return service.install(args.port, args.every, args.host)
        if args.action == "uninstall":
            return service.uninstall()
        return service.status()
    if args.cmd == "tray":
        cfg2 = load_config(args.config) if args.config else cfg
        host = _resolve_host(args.host)
        if host is None:
            return 2
        from clipforge.tray import run_tray
        run_tray(cfg2, host=host, port=args.port, every_h=args.every, config_path=args.config)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
