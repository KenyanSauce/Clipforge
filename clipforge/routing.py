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


def normalize_routes(value, platform="", account="") -> dict[str, str]:
    """A site -> account map from the current `routes` field or the old pair.

    Accepts both the on-disk dict and the dashboard's list of
    ``{"platform": ..., "account": ...}`` rows, so a save from either shape
    leaves one canonical map. The first route for a site wins: a clip carries a
    single `posted[platform]` flag, so two accounts on one site could never both
    publish it.
    """
    out: dict[str, str] = {}
    if isinstance(value, dict):
        rows = list(value.items())
    elif isinstance(value, (list, tuple)):
        rows = [(row.get("platform"), row.get("account")) for row in value
                if isinstance(row, dict)]
    else:
        rows = []
    for site, acct in rows:
        site, acct = normalize(site, acct)
        if site and site not in out:
            out[site] = acct
    if not out:  # entries saved before multi-destination support
        site, acct = normalize(platform, account)
        if site:
            out[site] = acct
    return out


def pinned(item: dict | None) -> dict[str, str]:
    """The sites a source intentionally named (empty = no pin at all)."""
    item = item or {}
    return normalize_routes(item.get("routes"), item.get("route_platform"),
                            item.get("route_account"))


def routes(cfg: dict, item: dict | None,
           targets: list[str] | None = None) -> dict[str, str]:
    """{platform: pinned account id or ""} this clip is allowed to post to.

    `targets` is the calling pass's own list (tests and explicit platform runs
    pass a subset); without it, every enabled platform counts. An empty dict
    means the clip cannot post anywhere right now — either no platform is
    enabled, or every site its source named is switched off. Keeping that clip
    queued is deliberate: turning a site back on should release it rather than
    silently publishing somewhere else.
    """
    allowed = list(targets) if targets is not None else enabled(cfg)
    wanted = pinned(item)
    if wanted:
        return {p: a for p, a in wanted.items() if p in allowed}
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
