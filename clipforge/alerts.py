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
        r = requests.post(url, json={"text": f"**{title}**\n{message}"[:1900]}, timeout=15)
        r.raise_for_status()
    except Exception as e:
        print(f"[alerts] could not deliver '{title}': {type(e).__name__}: {e}")
        return False
    alerts = st.d.setdefault("_alerts", {})
    alerts[key] = {"at": time.time(), "title": title}
    st._save()
    return True
