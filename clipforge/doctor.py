"""`main.py doctor` — verify deps and every poster credential before a live run."""
from collections import Counter
from pathlib import Path
from shutil import which

import requests

from . import bench as _bench
from . import config as _config


_ASR_RANK = {m: i for i, m in enumerate(("tiny", "base", "small", "medium", "large-v3"))}
# genre -> smallest model that reliably hears it, and why it needs one at all
_LOUD_GENRES = {
    "sitcom": ("small", "a laugh track buries half the lines"),
    "comedy": ("small", "audience laughter and music fight the dialogue"),
    "movie": ("base", "score and effects sit under the dialogue"),
    "action": ("base", "score and effects sit under the dialogue"),
    "sports": ("base", "the crowd fights the commentary"),
}


def _asr_hints(wh: dict, genres, measured: dict | None = None) -> list[str]:
    """Which whitelisted genres are transcribed by too small a model.

    A genre's transcript model only matters when a source actually uses that
    genre, so suggestions are driven by the source list, not by the picker's
    full genre menu. When this machine has been benchmarked, the advice is in
    its own numbers ("small measured 0.4x realtime here") instead of a spec
    sheet; without a measurement the genre minimum is the only claim made.
    """
    wh = wh or {}
    by = wh.get("by_genre") if isinstance(wh.get("by_genre"), dict) else {}
    picks = {str(g): str(m) for g, m in by.items() if m}
    if wh.get("sitcom_model") and "sitcom" not in picks:
        picks["sitcom"] = str(wh["sitcom_model"])
    default = str(wh.get("model") or "tiny")
    have = {str(g or "auto") for g in genres}
    runs = (measured or {}).get("models") or {}

    def speed(model: str) -> float:
        return float((runs.get(model) or {}).get("x_realtime") or 0)

    hints = []
    fastest = _bench.pick(measured) if runs else None
    if runs and fastest and default in runs and speed(default) and speed(default) < 1.0:
        if fastest != default:
            hints.append(f"{default} measured {speed(default):g}x realtime on this "
                         f"machine; {fastest} is the largest model that keeps up "
                         f"({speed(fastest):g}x)")
        else:
            hints.append(f"no measured model keeps up with realtime here — "
                         f"transcribing costs about {1 / max(speed(default), 0.01):.1f}x "
                         f"the source length before any editing")
    for genre in sorted(have):
        need = _LOUD_GENRES.get(genre)
        if not need:
            continue
        current = picks.get(genre, default)
        if _ASR_RANK.get(current, 99) >= _ASR_RANK.get(need[0], 99):
            continue
        measured_note = ""
        if speed(need[0]):
            measured_note = f" (measured {speed(need[0]):g}x realtime here)"
        hints.append(f"{genre} sources transcribe with {current}; {need[0]} is the "
                     f"smallest model that hears them ({need[1]}){measured_note}")
    unused = [f"{g}→{m}" for g, m in sorted(picks.items()) if g not in have]
    if unused:
        hints.append(f"no source uses {', '.join(unused)} — that pick changes nothing")
    return hints


def _routing_gaps(row: dict, entries: list[dict]) -> list[str]:
    """Why an account can never receive a clip from these sources.

    A page that only takes movie promos is silent forever if no source produces
    promos — the most confusing kind of "it just stopped posting".
    """
    rule = row.get("accepts") or {}
    produced = {
        "types": {str(e.get("content_type") or "clip") for e in entries},
        "genres": {str(e.get("genre") or "auto") for e in entries},
        "series": {str(e.get("series") or "") for e in entries if e.get("series")},
        "sources": {str(e.get("source_name") or "") for e in entries if e.get("source_name")},
    }
    gaps = []
    for field in ("types", "genres", "series", "sources"):
        wanted = [str(w) for w in (rule.get(field) or []) if str(w).strip()]
        if not wanted:
            continue
        avail = {v.lower() for v in produced[field] if v}
        if not (avail & {w.lower() for w in wanted}):
            gaps.append(f"{field} {'/'.join(wanted)} — no source produces that")
    return gaps


def _thinks(model: str, rows: list[dict]) -> bool:
    """Is this model a reasoning model? (Ollama reports it as a capability.)"""
    return any(m.get("id") == model and m.get("thinking") for m in rows)


def run_doctor(measure: bool = False, config_path: str | None = None) -> int:
    print("=== ClipForge doctor ===")

    print("\n[system]")
    print(f"  ffmpeg:         {'OK' if which('ffmpeg') else 'MISSING (winget install Gyan.FFmpeg / apt install ffmpeg)'}")
    try:
        import yt_dlp
        print(f"  yt-dlp:         OK ({yt_dlp.version.__version__})")
    except ImportError:
        print("  yt-dlp:         MISSING (pip install -r requirements.txt)")
    try:
        import faster_whisper  # noqa: F401
        print("  faster-whisper: OK (subtitles + highlight mode enabled)")
    except ImportError:
        print("  faster-whisper: not installed (optional: pip install -r requirements-subtitles.txt)")
    try:
        import googleapiclient  # noqa: F401
        print("  google client:  OK")
    except ImportError:
        print("  google client:  not installed (optional, YouTube posting: pip install -r requirements-posters.txt)")

    from . import accounts as _accounts

    print("\n[accounts]")
    for plat in ("tiktok", "youtube", "instagram", "facebook"):
        rows = _accounts.status(plat)
        ready = [r for r in rows if r["ready"] and r["enabled"]]
        def _line(r):
            out = r["label"]
            if not r["ready"]:
                out += f" (missing {', '.join(r['missing'])})"
            t = r.get("token") or {}
            if t.get("can_refresh"):
                left = t.get("expires_in_h")
                out += f" [token {'~' + str(int(left)) + 'h left' if left is not None else 'age unknown, will renew'}"
                out += ", stale]" if t.get("stale") else "]"
            return out
        detail = ", ".join(_line(r) for r in rows)
        print(f"  {plat:<10} {len(rows)} account(s), {len(ready)} ready — {detail}")

    print("\n[posters]")

    tiktok = _accounts.usable("tiktok", _accounts.accounts("tiktok"))
    if not tiktok:
        print("  tiktok:         no ready account -> poster will skip (add one in Setup & accounts)")
    else:
        tok = _accounts.resolved("tiktok", tiktok[0])["TIKTOK_ACCESS_TOKEN"]
        r = requests.get(
            "https://open.tiktokapis.com/v2/user/info/?fields=open_id",
            headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        label = tiktok[0].get("label") or tiktok[0]["id"]
        print(f"  tiktok:         {label}: {'token VALID' if r.ok else f'TOKEN REJECTED (HTTP {r.status_code})'}"
              f" ({len(tiktok)} ready account(s))")

    from . import creds as _creds
    sec = _creds.path_from_env("GOOGLE_CLIENT_SECRETS_FILE", "secrets/client_secret.json")
    tok_y = _accounts.default_token_file()
    if not sec.exists() or not tok_y.exists():
        print("  youtube:        missing client_secret/token file -> dashboard Setup & accounts (paste JSON, Connect this channel) or `python main.py youtube-auth`")
    else:
        try:
            from clipforge.posters.youtube import _service
            _service().videos().list(part="id", chart="mostPopular", maxResults=1).execute()
            print("  youtube:        primary channel credentials VALID (1 quota unit used)")
        except Exception as e:
            print(f"  youtube:        CREDENTIALS FAIL ({type(e).__name__})")

    def _meta(label, id_env, tok_env):
        rows = _accounts.usable(label, _accounts.accounts(label))
        if not rows:
            print(f"  {label:<15} no ready account (needs {id_env} + {tok_env}) -> poster will skip")
            return
        vals = _accounts.resolved(label, rows[0])
        pid, t = vals.get(id_env), vals.get(tok_env)
        r = requests.get(f"https://graph.facebook.com/v21.0/{pid}",
                         params={"fields": "id", "access_token": t}, timeout=20)
        who = rows[0].get("label") or rows[0]["id"]
        print(f"  {label:<15} {who}: {'token VALID' if r.ok else f'TOKEN REJECTED (HTTP {r.status_code})'}"
              f" ({len(rows)} ready account(s))")

    _meta("instagram", "IG_PAGE_ID", "IG_PAGE_TOKEN")
    _meta("facebook", "FB_PAGE_ID", "FB_PAGE_TOKEN")

    print("\n[config]")
    try:
        from .config import load_config
        cfg = load_config(config_path)
        measured = _bench.load(cfg)
        if measure:
            rec = _bench.measure(cfg)
            if rec.get("error"):
                print(f"  bench:         could not measure — {rec['error']}")
            else:
                measured = rec
        warn = 0
        system_on = bool((cfg.get("system") or {}).get("enabled", True))
        every_h = float((cfg.get("schedule") or {}).get("every_h") or 0)
        paused = bool((cfg.get("schedule") or {}).get("paused", False))
        print(f"  master switch: {'ON' if system_on else 'OFF — nothing runs or posts until the dashboard switch (top right) is on'}")
        if not system_on and every_h > 0:
            print(f"  auto-pilot:    ARMED every {every_h:g} h but the master switch is OFF — it will never fire")
            warn += 1
        elif every_h:
            print(f"  auto-pilot:    every {every_h:g} h"
                  + (" — PAUSED in the Scheduler card (survives restarts)" if paused else ""))
        else:
            print("  auto-pilot:    off (manual runs only)")
        from .config import max_run_hours
        limit_h = max_run_hours(cfg)
        print(f"  auto-stop:     {'any job still running after ' + format(limit_h, 'g') + ' h is stopped' if limit_h else 'off (system.max_run_hours = 0)'}")
        post = cfg.get("post", {})
        max_day = post.get("max_per_day", 8)
        if not (isinstance(max_day, (int, float)) and max_day >= 0):
            print(f"  max_per_day:   INVALID ({max_day!r} — must be a number ≥ 0; 0 = uncapped)")
            warn += 1
        else:
            print(f"  post cap:      OK ({int(max_day)} posts/day{' — UNCAPPED' if not max_day else ''})")
        from . import publishing
        raw_mode = post.get("mode")
        if raw_mode is not None and str(raw_mode).strip().lower() not in publishing.VALID:
            print(f"  post.mode:     INVALID ({raw_mode!r} — use 'manual' or 'auto')")
            warn += 1
        elif publishing.gate_off_fallback(cfg):
            print("  post.mode:     auto, but the quality gate is OFF — automatic "
                  "publishing is held for your ✓ until it is switched back on")
            warn += 1
        elif publishing.automatic(cfg):
            print("  publishing:    OK (auto — the quality gate reviews every clip before it posts)")
        else:
            print("  publishing:    OK (manual — nothing posts until you ✓ each clip)")
        keep_h = (cfg.get("storage") or {}).get("keep_hours", 24)
        if not (isinstance(keep_h, (int, float)) and keep_h > 0):
            print(f"  keep_hours:    INVALID ({keep_h!r} — must be > 0)")
            warn += 1
        else:
            print(f"  retention:     OK ({keep_h:g}h preview window after posting)")
        grade = (cfg.get("edit") or {}).get("grade", "")
        if grade not in ("", "warm", "cool", "pop", "mono", "cinema"):
            print(f"  edit.grade:    UNKNOWN PRESET ('{grade}' — use warm/cool/pop/mono/cinema)")
            warn += 1
        else:
            print(f"  edit.grade:    OK ('{grade or 'none'}')")
        edit = cfg.get("edit") or {}
        snap = edit.get("scene_snap") or {}
        if snap.get("enabled", True):
            tol = snap.get("tolerance", 0.75)
            print(f"  scene snap:    OK (edges land on shot changes, ±{tol:g}s outward)")
        else:
            print("  scene snap:    off (clips can start mid-shot)")
        wh = edit.get("whisper") or {}
        size = wh.get("model") or "tiny"
        by_genre = wh.get("by_genre") or {}
        picks = [f"{g}→{m}" for g, m in by_genre.items()]
        if wh.get("sitcom_model") and "sitcom" not in by_genre:
            picks.insert(0, f"sitcom→{wh['sitcom_model']}")
        extra = f" ({', '.join(picks)})" if picks else ""
        cached = 0
        cache_dir = Path((cfg.get("_paths") or {}).get("out") or "") / "asr_cache"
        if str(cache_dir) != "asr_cache" and cache_dir.is_dir():
            cached = len(list(cache_dir.glob("*.json")))
        tail = f" · {cached} cached" if cached else ""
        run = ((measured or {}).get("models") or {}).get(size) or {}
        if run.get("x_realtime"):
            speed = f" · measured {run['x_realtime']:g}x realtime on this machine"
        else:
            speed = " — ~2x realtime on 4 cores" if size == "base" else ""
        print(f"  transcripts:   {size}{extra} ({wh.get('compute_type') or 'int8'}, CPU{speed}){tail}")
        if not run.get("x_realtime"):
            print("  asr speed:     not measured here — `main.py bench` times a short "
                  "sample (or `doctor --measure`) so the advice below is yours, not a spec sheet")
        mot = edit.get("motion") or {}
        if mot.get("enabled", True):
            print(f"  motion picks:  OK (sampling {mot.get('fps', 4):g} fps, "
                  f"up to {mot.get('weight', 3):g} points per window)")
        else:
            print("  motion picks:  off (windows ranked on words only)")
        ai = _config.ai_settings(cfg)
        if not ai.get("enabled"):
            print("  ai ranking:    off (heuristics only)")
        else:
            from . import scoring
            for key in (ai.get("tasks") or {}):
                if key not in scoring.TASKS:
                    print(f"  ai tasks:      unknown task '{key}' in ai.tasks "
                          f"(valid: {', '.join(scoring.TASKS)})")
                    warn += 1
            host = str(ai.get("base_url") or scoring.DEFAULT_BASE)
            local = scoring.is_local(ai)
            chosen = scoring.resolve_model(ai, "rank")
            model = str(chosen.get("model") or scoring.DEFAULT_MODEL)
            if not scoring.key_for(ai) and not local:
                print(f"  ai ranking:    ON but NO KEY — {model} at {host} "
                      f"will be skipped (dashboard → AI moment ranking → "
                      f"{ai.get('key_env') or 'AI_API_KEY'})")
                warn += 1
            else:
                how = "local, no key needed" if local else "key set"
                if chosen.get("auto"):
                    how += ", auto"
                print(f"  ai ranking:    OK ({model} at {host}, {how})")
                if chosen.get("auto"):
                    print(f"  ai choice:     auto → {model} for {chosen.get('label')} "
                          f"({chosen.get('reason')})")
                elif chosen.get("source") == "task":
                    print(f"  ai choice:     pinned for {chosen.get('label')}")
                if chosen.get("error") and local:
                    print(f"  ai choice:     {chosen['error']} — ranking will fall back "
                          f"to the heuristics")
                    warn += 1
                if local:
                    got = scoring.list_models(ai, timeout=2, detail=True)
                    rows = got.get("models") or []
                    names = [m["id"] for m in rows]
                    shown = [f"{n} (thinks)" if _thinks(n, rows) else n for n in names]
                    if names and model not in names and model + ":latest" not in names:
                        print(f"  installed:     {', '.join(shown)}")
                        print(f"                 '{model}' is not one of them — "
                              f"ranking will fall back to the heuristics")
                        warn += 1
                    elif not names:
                        print(f"  installed:     none found ({got.get('error') or 'endpoint silent'})")
                        warn += 1
                    elif _thinks(model, rows) or _thinks(model + ":latest", rows):
                        print(f"  ai model:      {model} is a thinking model — it may return "
                              f"reasoning instead of scores; prefer one without (thinks) "
                              f"for ranking")
                        warn += 1
                    active = [t for t, on in (
                        ("edit", (edit.get("ai_edit") or {}).get("enabled")),
                        ("copy", ai.get("copy_enabled")),
                        ("translate", ai.get("translate_to")),
                        ("trends", True)) if on]
                    for t in active:
                        p = scoring.resolve_model(ai, t)
                        label_t = (scoring.TASKS.get(t) or {}).get("label", t)
                        mt = str(p.get("model") or "")
                        why_bad = (
                            p.get("error") or "no suitable model" if not mt
                            else f"'{mt}' is not installed" if (
                                names and mt not in names and mt + ":latest" not in names)
                            else f"{mt} is a thinking model — {label_t} needs a direct "
                                 "JSON answer" if (_thinks(mt, rows) or
                                                    _thinks(mt + ":latest", rows)) else "")
                        if why_bad:
                            print(f"  ai {t:<10}   {why_bad} — this pass will use the fallback")
                            warn += 1
                    if ai.get("auto_model"):
                        picks = scoring.auto_picks(ai, listing=got)
                        others = [
                            f"{(scoring.TASKS.get(t) or {}).get('label', t)} → {p['model']}"
                            for t, p in picks.items()
                            if t != "rank" and p.get("model") and p["model"] != model]
                        if others:
                            print(f"  ai tasks:      {' · '.join(others)}")
                            if any(p.get("measured") for p in picks.values()):
                                print("                 (chosen by the last models --compare run)")
                ai_edit = bool((edit.get("ai_edit") or {}).get("enabled"))
                print(f"  ai edit pass:  {'ON — caption/hook + filler trim per clip' if ai_edit else 'off'}")
                print(f"  ai copy:       {'ON — title/description/hashtags per clip' if ai.get('copy_enabled') else 'off'}")
        music = (edit.get("music") or {}).get("path", "")
        if music and not Path(str(music)).expanduser().exists():
            print(f"  edit.music:    FILE NOT FOUND ({music} — music bed will be skipped)")
            warn += 1
        else:
            print(f"  music bed:     {'OK (' + str(music) + ')' if music else 'off (no path set)'}")
        wl = (cfg.get("sources") or {}).get("whitelist", [])
        entries: list[dict] = []
        if not wl:
            print("  whitelist:     EMPTY — runs will find nothing (add clip-friendly channels)")
            warn += 1
        else:
            print(f"  whitelist:     OK ({len(wl)} source(s))")
            from .fetch import _normalize_source
            entries = [_normalize_source(w) for w in wl]
            mix = Counter(e["content_type"] for e in entries)
            libs = sorted({e["source_name"] for e in entries if e.get("source_name")})
            picks = sum(1 for e in entries if e.get("pick") == "random")
            print("  source mix:    " + ", ".join(f"{n} {t}" for t, n in sorted(mix.items()))
                  + (f" · libraries: {', '.join(libs)}" if libs else "")
                  + (f" · {picks} random" if picks else ""))
            for hint in _asr_hints(wh, [e["genre"] for e in entries], measured):
                print(f"  asr hint:      {hint}")
            routed = []
            for plat in ("tiktok", "youtube", "instagram", "facebook"):
                for row in _accounts.status(plat):
                    if not row.get("enabled") or not row.get("accepts"):
                        continue
                    lanes = ", ".join(f"{k}={'/'.join(v)}" for k, v in row["accepts"].items())
                    routed.append(f"{plat}/{row['label']} ({lanes})")
            if routed:
                print("  pages:         " + " · ".join(routed))
                for row in [r for p in ("tiktok", "youtube", "instagram", "facebook")
                            for r in _accounts.status(p) if r.get("enabled") and r.get("accepts")]:
                    gaps = _routing_gaps(row, entries)
                    if gaps:
                        print(f"  ⚠ {row['label']} can never post: {'; '.join(gaps)}")
                        print("                (add a source that produces it, or loosen this "
                              "page's filters in Setup & accounts)")
                        warn += 1
        enabled = [p for p, pc in post.items() if isinstance(pc, dict) and pc.get("enabled")]
        if not enabled:
            print("  posters:       none enabled — nothing will publish")
            warn += 1
        else:
            print(f"  posters:       {', '.join(enabled)}")
        from . import compliance
        print("\n[compliance]")
        for row in compliance.checks(cfg):
            mark = {"risk": "✗", "warn": "⚠", "info": "·", "ok": "✓"}.get(row["level"], "·")
            print(f"  {mark} {row['area']:<13} {row['message']}")
        q = cfg.get("quality") or {}
        if q.get("enabled", True):
            words = len(q.get("block_words") or [])
            floors = []
            if q.get("min_height"):
                floors.append(f"min {q['min_height']}p")
            if q.get("min_video_kbps"):
                floors.append(f"min {q['min_video_kbps']} kbps")
            extra = (", " + ", ".join(floors)) if floors else ""
            print(f"  quality gate:  ON (dup distance {q.get('duplicate_distance', 6)}, "
                  f"{q.get('min_seconds', 5)}-{q.get('max_seconds', 180)}s, {words} blocked word(s){extra})")
        else:
            print("  quality gate:  OFF — silent/black/duplicate clips will be published")
        if warn:
            print(f"\n  ⚠ {warn} config item(s) need attention above")
    except Exception as e:
        print(f"  config:        could not validate ({type(e).__name__}: {e})")

    from . import host
    if host.configured():
        ig_host = ("handled automatically — each clip is attached to your "
                   "GITHUB_HOST_REPO release and posted by URL")
    else:
        ig_host = ("set GITHUB_HOST_TOKEN + GITHUB_HOST_REPO to host clips from\n"
                   "the run itself, or IG_PUBLIC_VIDEOS_BASE_URL for a static host of your own")
    print(f"\nNote: Instagram takes a URL, not an upload, so it needs the clip public first —\n{ig_host}.")
    return 0
