"""Optional webhook alerts — so a silent failure does not stay silent.

Set `alerts.webhook_url` in config.json to any endpoint that accepts a JSON
POST with a `text` field (Discord, Slack, Google Chat, ntfy, a Zapier catch
hook, your own server). Nothing is sent when the URL is empty, and every alert
is rate limited per key so a broken token cannot spam you hundreds of times.

Failures are swallowed on purpose: alerting must never break posting.
"""
import time

MIN_INTERVAL_S = 6 * 3600  # one alert per key per 6 hours


def _last_sent(st, key: str) -> float:
    try:
        return float(((st.d.get("_alerts") or {}).get(key) or {}).get("at") or 0)
    except (TypeError, ValueError):
        return 0.0


def _payload(url: str, title: str, message: str) -> tuple[str, dict]:
    """ntfy wants {topic, title, message}; everyone else wants {text}.

    A topic URL like https://ntfy.sh/my-topic is the whole configuration: the
    topic is the last path segment, and publish goes to the server root. ntfy
    needs no account and no key, which is why it is the default suggestion.
    """
    from urllib.parse import urlparse
    u = urlparse(url)
    if u.netloc.endswith("ntfy.sh") or u.scheme == "ntfy":
        topic = (u.path or "").strip("/").split("/")[-1]
        root = f"{u.scheme or 'https'}://{u.netloc or 'ntfy.sh'}/"
        body = {"topic": topic, "title": title[:120], "message": message[:1900],
                "tags": ["robot"]}
        return root, body
    return url, {"text": f"**{title}**\n{message}"[:1900]}


def auto_stop(cfg: dict, names: list[str], limit_h: float) -> bool:
    """Tell the user a run was killed for outliving system.max_run_hours.

    Called by the dashboard watchdog and by a run's own guard, so the message
    is identical whichever one noticed. The key includes the job names, which
    keeps the ordinary rate limit from hiding a second, different stuck run.
    """
    names = [n for n in names if n]
    if not names or not ((cfg.get("alerts") or {}).get("webhook_url") or "").strip():
        return False
    try:
        from .state import State
        who = ", ".join(names)
        return notify(
            cfg, State(cfg["_paths"]["state"]), f"auto-stop:{who}",
            "ClipForge: stopped a stuck run",
            f"{who} ran longer than {limit_h:g}h (system.max_run_hours) and was stopped. "
            f"Check its log; raise the limit if this run was legitimate.")
    except Exception as e:   # alerting must never break the guard
        print(f"[alerts] auto-stop message skipped: {type(e).__name__}: {e}", flush=True)
        return False


def notify(cfg: dict, st, key: str, title: str, message: str,
           min_interval: float = MIN_INTERVAL_S) -> bool:
    """POST one alert unless it was already sent recently. True = sent."""
    url = ((cfg.get("alerts") or {}).get("webhook_url") or "").strip()
    if not url or st is None:
        return False
    if time.time() - _last_sent(st, key) < min_interval:
        return False
    try:
        import requests
        target, body = _payload(url, title, message)
        r = requests.post(target, json=body, timeout=15)
        r.raise_for_status()
    except Exception as e:
        print(f"[alerts] could not deliver '{title}': {type(e).__name__}: {e}")
        return False
    alerts = st.d.setdefault("_alerts", {})
    alerts[key] = {"at": time.time(), "title": title}
    st._save()
    return True
