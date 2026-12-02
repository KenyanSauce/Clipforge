"""Which site/account a source's clips may publish to.

A whitelist entry can pin its output: `platform` names the site (or app) and
`account` names one of that site's linked accounts. Both are optional, so an
entry without them keeps the old behaviour — every enabled platform, with the
publisher picking the best ready account.

The route travels with every clip as `route_platform` / `route_account`, because
posting runs later and must not depend on the whitelist still saying the same
thing (or even the same URL).
"""
from . import accounts


PLATFORMS = ("youtube", "tiktok", "instagram", "facebook")


def normalize(platform, account="") -> tuple[str, str]:
    """A valid (site, account id) pair; both empty means "no pin"."""
    site = str(platform or "").strip().lower()
    if site not in PLATFORMS:
        site = ""
    acct = str(account or "").strip() if site else ""
    return site, acct


def enabled(cfg: dict) -> list[str]:
    """Enabled platforms, in the build's usual order."""
    post = cfg.get("post") or {}
    return [p for p in PLATFORMS
            if isinstance(post.get(p), dict) and post[p].get("enabled")]


def routes(cfg: dict, item: dict | None,
           targets: list[str] | None = None) -> dict[str, str]:
    """{platform: pinned account id or ""} this clip is allowed to post to.

    `targets` is the calling pass's own list (tests and explicit platform runs
    pass a subset); without it, every enabled platform counts. An empty dict
    means the clip cannot post anywhere right now — either no platform is
    enabled, or its source is pinned to a site that is switched off. Keeping that
    clip queued is deliberate: turning the site back on should release it rather
    than silently publishing somewhere else.
    """
    item = item or {}
    site, acct = normalize(item.get("route_platform"),
                           item.get("route_account"))
    allowed = list(targets) if targets is not None else enabled(cfg)
    if site:
        return {site: acct} if site in allowed else {}
    return {p: "" for p in allowed}


def account_row(platform: str, account_id: str) -> dict | None:
    """The configured account with this id, if it still exists."""
    for row in accounts.accounts(platform):
        if row["id"] == account_id:
            return row
    return None


def label(platform: str, account_id: str = "") -> str:
    """Human-readable destination for logs, plans and errors."""
    names = {"youtube": "YouTube", "tiktok": "TikTok",
             "instagram": "Instagram", "facebook": "Facebook"}
    site = names.get(platform, platform)
    if not account_id:
        return site
    row = account_row(platform, account_id)
    who = (row or {}).get("label") or (row or {}).get("channel") or account_id
    return f"{site}/{who}"
