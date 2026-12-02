"""`main.py plan` — what the next posting pass would do, without doing it.

Read-only: no downloads, no renders, no token refreshes, no posts. It answers the
three questions that matter before leaving the thing running for weeks:

  * which queued clip goes to which page (and why a clip goes nowhere),
  * whether caps / pacing / approval would hold anything back,
  * which sources are due to be polled — and which pages nothing can ever feed.
"""
import time

from . import accounts, publishing, routing
from .fetch import _due, _normalize_source
from .state import State


def _fmt_ago(hours: float | None) -> str:
    if hours is None:
        return "never"
    if hours < 1:
        return "under an hour ago"
    if hours < 48:
        return f"{int(hours)}h ago"
    return f"{int(hours // 24)}d ago"


def _label(platform: str, rows: list[dict], account_id: str | None) -> str:
    for row in rows:
        if row["id"] == account_id:
            return f"{platform}/{row['label']}"
    return platform


def run(cfg: dict, out=print) -> int:
    from main import _default_account_cap, _last_post_epoch, _posted_today, _posted_today_by_account

    st = State(cfg["_paths"]["state"])
    post = cfg.get("post") or {}
    targets = [p for p, pc in post.items() if isinstance(pc, dict) and pc.get("enabled")]
    hold = publishing.requires_approval(cfg)
    entries = [_normalize_source(w) for w in (cfg.get("sources", {}).get("whitelist") or [])]

    out("ClipForge plan — nothing is downloaded, rendered or posted by this command.")

    if not targets:
        out("\nNo platform is enabled, so nothing could post. Turn one on in Setup & accounts.")
        return 1

    rows = {p: accounts.accounts(p) for p in targets}
    usable = {p: accounts.usable(p, rows[p]) for p in targets}
    pages = {p: [s for s in accounts.status(p) if s.get("enabled")] for p in targets}
    caps = {p: _default_account_cap(post, p) for p in targets}
    pending = st.pending_posts(targets, require_approved=hold)
    held_route = sum(1 for _k, v in pending if not routing.routes(cfg, v, targets))
    pending = [(k, v) for k, v in pending if routing.routes(cfg, v, targets)]
    unapproved = 0
    if hold:
        unapproved = len([1 for _k, v in st.pending_posts(targets, require_approved=False)
                          if not v.get("approved")])

    # ---------------------------------------------------------------- queue ---
    out(f"\n[queue] {len(pending)} clip(s) waiting"
        + (" — manual publishing is ON, only ✅ clips post" if hold else ""))
    if unapproved:
        out(f"  ({unapproved} more rendered clip(s) are waiting for ✅ in the dashboard)")
    if held_route:
        out(f"  ({held_route} clip(s) are pinned to a source site that is switched off — "
            "turn it on to release them)")
    used = _posted_today_by_account(st)
    idle: dict[str, int] = {}
    unrouted: dict[str, int] = {}
    no_acct: dict[str, int] = {}
    quota: dict[str, int] = {}
    routable = 0
    for key, item in pending:
        title = (item.get("title") or key)[:40]
        kind = item.get("content_type") or "clip"
        lane = " · ".join(x for x in (kind, item.get("genre") or "auto",
                                      item.get("series") or "", item.get("source_name") or "") if x)
        where, why = [], []
        for platform, want in routing.routes(cfg, item, targets).items():
            if item.get("posted", {}).get(platform):
                continue
            if want:
                acct = next((a for a in rows[platform]
                             if a.get("id") == want), None)
                if acct is None or acct not in usable[platform]:
                    why.append(f"{platform}: routed to {want}, which is off or not ready")
                    no_acct[platform] = no_acct.get(platform, 0) + 1
                    continue
                acct_cap = accounts.quota(acct, caps[platform])
                if acct_cap > 0 and used.get(platform, {}).get(want, 0) >= acct_cap:
                    why.append(f"{platform}: routed account {want} is at its daily cap")
                    quota[platform] = quota.get(platform, 0) + 1
                    continue
                where.append(_label(platform, rows[platform], acct["id"]))
                continue
            acct = accounts.choose(usable[platform], used.get(platform, {}),
                                   key, caps[platform], clip=item)
            if acct is None:
                ready = [s for s in pages[platform] if s["ready"]]
                accepts = lambda s: accounts.accepts({"accepts": s.get("accepts") or {}}, item)
                if not any(accepts(s) for s in pages[platform]):
                    why.append(f"{platform}: no page accepts this kind of clip")
                    unrouted[platform] = unrouted.get(platform, 0) + 1
                elif not any(accepts(s) for s in ready):
                    why.append(f"{platform}: the page that accepts it is not ready"
                               " (credentials missing or switched off)")
                    no_acct[platform] = no_acct.get(platform, 0) + 1
                else:
                    why.append(f"{platform}: every accepting page is at its daily cap")
                    quota[platform] = quota.get(platform, 0) + 1
                continue
            where.append(_label(platform, rows[platform], acct["id"]))
        routable += 1 if where else 0
        dest = ", ".join(where) if where else (why[0] if why else "nothing to post to")
        out(f"  {title:<40} [{lane}] -> {dest}")

    # --------------------------------------------------------------- limits ---
    notes = []
    budget = len(pending)
    max_day = int(post.get("max_per_day", 8) or 0)
    done = sum(_posted_today(st).values())
    if max_day > 0:
        left = max(0, max_day - done)
        if left < budget:
            notes.append(f"daily cap: {done}/{max_day} used — {budget - left} clip(s) would slip to tomorrow")
            budget = left
    max_run = int(post.get("max_per_run", 0) or 0)
    if max_run > 0 and budget > max_run:
        notes.append(f"per-run ceiling: an automatic run releases {max_run} at a time")
        budget = max_run
    # automatic mode's optional review window holds fresh clips for a while, so
    # they are not part of what the next run may release
    in_window = [k for k, v in pending if publishing.review_left(cfg, v) > 0]
    if in_window:
        mins = publishing.review_window_seconds(cfg) / 60
        notes.append(f"review window: {len(in_window)} clip(s) are still inside their "
                     f"{mins:g} min window — they post themselves after that unless you "
                     "✓ them or delete them first")
        budget = max(0, budget - len(in_window))
    spacing = float(post.get("spacing_minutes", 0) or 0)
    last = _last_post_epoch(st)
    if spacing > 0 and last is not None:
        wait = spacing * 60 - (time.time() - last)
        if wait > 0:
            notes.append(f"release pacing: last post {_fmt_ago((time.time() - last) / 3600)} — "
                         f"an automatic run would wait {int(wait // 60) + 1} min "
                         f"(“Post now” in the dashboard ignores pacing)")
            budget = 0
    out(f"\n[would post] {min(budget, routable)} clip(s) on the next automatic run"
        + (f" · last post {_fmt_ago((time.time() - last) / 3600)}" if last else " · nothing posted yet"))
    out(f"  · publishing mode: {publishing.summary(cfg)}")
    for note in notes:
        out(f"  · {note}")
    for platform, n in quota.items():
        out(f"  · {platform}: {n} clip(s) held — every account is at its daily cap")
    for platform, n in unrouted.items():
        out(f"  · {platform}: {n} clip(s) match no account's filters")
    for platform, n in no_acct.items():
        out(f"  · {platform}: {n} clip(s) held — no ready account (credentials missing or switched off)")

    # -------------------------------------------------------------- sources ---
    if not entries:
        out("\n[sources] none configured — runs will find nothing to clip")
    else:
        from .doctor import _routing_gaps
        out(f"\n[sources] {len(entries)} configured")
        idle_pages: list[str] = []
        for e in entries:
            due = _due(st, e["url"], e.get("every") or float(
                (cfg.get("fetch") or {}).get("poll_every_h", 0) or 0) or None)
            lane = " · ".join(x for x in (e["content_type"], e["genre"], e.get("series") or "",
                                          e.get("source_name") or "") if x)
            extra = [f"pick {e['pick']}"] if e.get("pick") == "random" else []
            if e.get("every"):
                extra.append(f"every {e['every']:g}h")
            probe = {"content_type": e["content_type"], "genre": e["genre"],
                     "series": e.get("series") or "", "source_name": e.get("source_name") or ""}
            pinned = routing.normalize_routes(e.get("routes"), e.get("platform"),
                                              e.get("account"))
            if pinned:
                extra.append("to " + ", ".join(routing.label(p, a)
                                               for p, a in pinned.items()))
            feed_targets = [p for p in targets if not pinned or p in pinned]
            feeds = []
            if pinned and not feed_targets:
                feeds = ["held — pinned site is switched off"]
            for p in feed_targets:
                want = pinned.get(p, "")
                for page in pages[p]:
                    if want and page["id"] != want:
                        continue
                    if not want and not accounts.accepts(
                            {"accepts": page.get("accepts") or {}}, probe):
                        continue
                    feeds.append(f"{p}/{page['label']}" + ("" if page["ready"] else " (not ready)"))
            state_txt = "due now" if due else "waiting"
            out(f"  {state_txt:<9} {e['url'][:52]:<52} [{lane}]"
                + (f" ({', '.join(extra)})" if extra else "")
                + (" -> " + ", ".join(feeds) if feeds else " -> NO PAGE ACCEPTS THIS"))
            if not feeds:
                idle_pages.append(f"{e['url'][:40]} [{lane}]")
        # a page whose filters no source can satisfy goes quiet forever
        for platform in targets:
            for row in pages[platform]:
                if not row.get("accepts"):
                    continue
                gaps = _routing_gaps(row, entries)
                if gaps:
                    idle_pages.append(f"{platform}/{row['label']}: " + "; ".join(gaps))
        if idle_pages:
            out("\n[idle] these would never post with today's config:")
            for line in dict.fromkeys(idle_pages):
                out(f"  ⚠ {line}")
    return 0
