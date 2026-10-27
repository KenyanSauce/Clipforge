"""One-click account connection — you sign in on the provider's own page.

The dashboard's **Connect** button (or `python main.py connect tiktok`) opens
TikTok's or Meta's own login page. You sign in however that account signs in —
email code, phone, passkey, 2FA — and approve the app. ClipForge only ever
receives the token that comes back; no password is asked for, typed in or
stored. That is also the only route the providers offer, which is why it does
not break when they change their login page.

The exchange is the standard authorization code flow:

  1. open  <provider>/authorize?client_id…&redirect_uri=http://127.0.0.1…&state=…
  2. the browser lands on a tiny local server with ?code=…&state=…
  3. POST that code to the provider's token endpoint
  4. save the access (+ refresh) token against the account

TikTok access tokens last 24 h, but the refresh token lives 365 days and renews
without a human, so a connected account keeps posting on its own.
"""
import hashlib
import os
import secrets as _rand
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import accounts, creds

PORT = int(os.environ.get("CLIPFORGE_OAUTH_PORT", "8790"))
# Must match a redirect URI registered in the provider's app, character for
# character — including the port. TikTok accepts only localhost / 127.0.0.1
# redirect URIs with an explicit port, which is exactly what this is.
REDIRECT = os.environ.get("CLIPFORGE_OAUTH_REDIRECT",
                          f"http://127.0.0.1:{PORT}/callback")
TIMEOUT_S = float(os.environ.get("CLIPFORGE_OAUTH_TIMEOUT", "300"))

TT_AUTHORIZE = "https://www.tiktok.com/v2/auth/authorize/"
TT_TOKEN = "https://open.tiktokapis.com/v2/oauth/token/"
TT_SCOPES = "user.info.basic,video.publish,video.upload"

META_AUTHORIZE = "https://www.facebook.com/v21.0/dialog/oauth"
META_GRAPH = "https://graph.facebook.com/v21.0"
META_SCOPES = ("pages_show_list,pages_read_engagement,pages_manage_posts,"
               "read_insights,instagram_basic,instagram_content_publish,"
               "business_management")
PAGE_FIELDS = "id,name,access_token,instagram_business_account"


def pkce_pair() -> tuple[str, str]:
    """(verifier, challenge) for TikTok's desktop flow.

    Note the encoding: TikTok's desktop docs ask for the **hex** SHA-256 of the
    verifier, not the base64url form RFC 7636 uses. Sending base64url is
    rejected at the token endpoint, so this follows TikTok's spec.
    """
    verifier = _rand.token_urlsafe(48)      # 64 unreserved chars, 43-128 allowed
    return verifier, hashlib.sha256(verifier.encode()).hexdigest()


def tiktok_url(client_key: str, redirect: str, state: str, challenge: str) -> str:
    q = urllib.parse.urlencode({
        "client_key": client_key, "scope": TT_SCOPES, "response_type": "code",
        "redirect_uri": redirect, "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256",
    })
    return f"{TT_AUTHORIZE}?{q}"


def meta_url(app_id: str, redirect: str, state: str, scopes: str = META_SCOPES) -> str:
    q = urllib.parse.urlencode({
        "client_id": app_id, "redirect_uri": redirect, "state": state,
        "response_type": "code", "scope": scopes,
    })
    return f"{META_AUTHORIZE}?{q}"


class _Callback:
    """One-shot local server that receives the provider's redirect."""

    def __init__(self, port: int):
        self.params: dict[str, str] = {}
        self._got = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                flat = {k: v[0] for k, v in q.items() if v}
                if "code" in flat or "error" in flat:
                    owner.params = flat
                    owner._got.set()
                body = (
                    "<!doctype html><meta charset='utf-8'><title>ClipForge</title>"
                    "<body style='font-family:system-ui;padding:3rem;background:#0e1020;"
                    "color:#e7e9ff'><h2>ClipForge is connected.</h2>"
                    "<p>You can close this window and go back to the app.</p>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", port), Handler)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def wait(self, timeout: float) -> dict | None:
        try:
            return dict(self.params) if self._got.wait(timeout) else None
        finally:
            self.srv.shutdown()
            self.srv.server_close()


def _port_of(redirect: str) -> int:
    u = urllib.parse.urlparse(redirect)
    if u.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"the callback {redirect} is not on this machine — set "
                         f"CLIPFORGE_OAUTH_REDIRECT to a localhost URL")
    return u.port or 80


def _await(url: str, redirect: str, state: str, timeout: float,
           open_browser: bool) -> dict:
    """Open the consent page and wait for the local callback. Returns params."""
    try:
        cb = _Callback(_port_of(redirect))
    except OSError as e:
        return {"error": f"cannot listen on the callback port ({e}) — "
                         f"another Connect may still be open"}
    except ValueError as e:
        return {"error": str(e)}
    # flush so the URL shows in the dashboard's Connect log straight away — the
    # browser may be blocked, and then this line is the only way in.
    print(f"\nOpen this page and approve ClipForge:\n{url}\n", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    got = cb.wait(timeout)
    if got is None:
        return {"error": f"nothing came back within {int(timeout)}s — "
                         f"the consent window was probably closed"}
    if got.get("error"):
        return {"error": got.get("error_description") or got["error"]}
    if got.get("state") != state:
        return {"error": "the callback did not belong to this request (state mismatch)"}
    if not got.get("code"):
        return {"error": "the provider did not return a code"}
    return got


def _post_form(url: str, form: dict) -> dict:
    import requests
    return requests.post(url, data=form, timeout=30).json()


def _get_json(url: str, params: dict) -> dict:
    import requests
    return requests.get(url, params=params, timeout=30).json()


def exchange_tiktok(client_key: str, client_secret: str, code: str,
                    verifier: str, redirect: str) -> dict:
    data = _post_form(TT_TOKEN, {
        "client_key": client_key, "client_secret": client_secret, "code": code,
        "grant_type": "authorization_code", "redirect_uri": redirect,
        "code_verifier": verifier,
    }) or {}
    if not data.get("access_token"):
        raise RuntimeError(data.get("error_description") or data.get("error")
                           or "TikTok returned no access_token")
    return data


def connect_tiktok(account_id: str = "", open_browser: bool = True,
                   timeout: float = TIMEOUT_S, redirect: str = REDIRECT) -> dict:
    client_key = creds.get("TIKTOK_CLIENT_KEY")
    client_secret = creds.get("TIKTOK_CLIENT_SECRET")
    missing = [n for n, v in (("TIKTOK_CLIENT_KEY", client_key),
                              ("TIKTOK_CLIENT_SECRET", client_secret)) if not v]
    if missing:
        return {"ok": False, "error": f"save {' and '.join(missing)} first — one TikTok "
                                      f"developer app is shared by every account"}
    verifier, challenge = pkce_pair()
    state = _rand.token_urlsafe(16)
    got = _await(tiktok_url(client_key, redirect, state, challenge), redirect,
                 state, timeout, open_browser)
    if "code" not in got:
        return {"ok": False, "error": got.get("error") or "authorization failed"}
    try:
        data = exchange_tiktok(client_key, client_secret, got["code"], verifier, redirect)
    except Exception as e:
        return {"ok": False, "error": f"TikTok rejected the exchange: {e}"}

    aid = account_id or accounts.DEFAULT_ID
    accounts.set_creds("tiktok", aid, {
        "TIKTOK_ACCESS_TOKEN": data.get("access_token", ""),
        "TIKTOK_REFRESH_TOKEN": data.get("refresh_token", ""),
    })
    creds.set_many({"TIKTOK_CLIENT_KEY": client_key,
                    "TIKTOK_CLIENT_SECRET": client_secret})

    # A token alone is not proof that a post will be accepted. Ask TikTok which
    # privacy levels this account offers, so a private account is caught here
    # instead of at the one moment it matters — when a clip is going out.
    from .posters import tiktok as tiktok_api  # local import: keeps import light
    reach = tiktok_api.postability(data.get("access_token", ""))
    summary = "TikTok connected"
    if reach["privacy_level"]:
        summary += f" — posts go out as {reach['privacy_level']}"
    summary += " — the 24h token now renews itself for 365 days"

    scope = data.get("scope") or ""
    if "video.publish" not in scope:
        warn = "this app was not granted video.publish, so TikTok will refuse to post"
    elif reach["public"] is False:
        warn = ("TikTok offers this account only SELF_ONLY posts (it is a private "
                "account) — flip the account public or the clips stay unlisted")
    else:
        warn = ""
    return {"ok": True, "platform": "tiktok", "account": aid,
            "summary": summary, "warn": warn, "renews": "refresh token lasts 365 days",
            **reach}


def _meta_error(payload: dict) -> str:
    err = (payload or {}).get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("type") or err)
    return str(err or "")


def _choose_page(platform: str, pages: list[dict], want: str) -> tuple[dict | None, str]:
    if want:
        for p in pages:
            if str(p.get("id")) == str(want):
                return p, ""
        return None, f"page {want} is not in this login's pages"
    usable = [p for p in pages if p.get("access_token")]
    if platform == "instagram":
        usable = [p for p in usable
                  if (p.get("instagram_business_account") or {}).get("id")]
        if not usable:
            return None, ("no Facebook page on this login has an Instagram business "
                          "account linked — link one in the Meta business settings")
    if len(usable) == 1:
        return usable[0], ""
    return None, (f"this login manages {len(usable)} pages — pick one with "
                  f"--page <id>: " + ", ".join(f"{p.get('name')} ({p.get('id')})"
                                               for p in usable))


def connect_meta(platform: str, account_id: str = "", page: str = "",
                 open_browser: bool = True, timeout: float = TIMEOUT_S,
                 redirect: str = REDIRECT) -> dict:
    if platform not in ("instagram", "facebook"):
        return {"ok": False, "error": "connect_meta handles instagram and facebook only"}
    app_id = creds.get("META_APP_ID")
    app_secret = creds.get("META_APP_SECRET")
    missing = [n for n, v in (("META_APP_ID", app_id), ("META_APP_SECRET", app_secret))
               if not v]
    if missing:
        return {"ok": False, "error": f"save {' and '.join(missing)} first — one Meta app "
                                      f"is shared by every page"}
    state = _rand.token_urlsafe(16)
    got = _await(meta_url(app_id, redirect, state), redirect, state, timeout, open_browser)
    if "code" not in got:
        return {"ok": False, "error": got.get("error") or "authorization failed"}

    try:
        short = _get_json(f"{META_GRAPH}/oauth/access_token", {
            "client_id": app_id, "client_secret": app_secret,
            "redirect_uri": redirect, "code": got["code"]}) or {}
        token = short.get("access_token")
        if not token:
            return {"ok": False, "error": _meta_error(short) or "Meta returned no access_token"}
        ext = _get_json(f"{META_GRAPH}/oauth/access_token", {
            "grant_type": "fb_exchange_token", "client_id": app_id,
            "client_secret": app_secret, "fb_exchange_token": token}) or {}
        long_tok = ext.get("access_token") or token
        listed = _get_json(f"{META_GRAPH}/me/accounts",
                           {"access_token": long_tok, "fields": PAGE_FIELDS}) or {}
    except Exception as e:
        return {"ok": False, "error": f"Meta said: {e}"}

    if _meta_error(listed):
        return {"ok": False, "error": _meta_error(listed)}
    pages = listed.get("data") or []
    if not pages:
        return {"ok": False, "error": "this login administers no Facebook pages — "
                                      "add your page to this Facebook account first"}
    chosen, why = _choose_page(platform, pages, page)
    if chosen is None:
        return {"ok": False, "error": why, "pages": pages}

    creds.set_many({"META_APP_ID": app_id, "META_APP_SECRET": app_secret,
                    "META_USER_TOKEN": long_tok})
    aid = account_id or accounts.DEFAULT_ID
    if platform == "facebook":
        accounts.set_creds("facebook", aid, {"FB_PAGE_ID": str(chosen["id"]),
                                             "FB_PAGE_TOKEN": chosen["access_token"]})
        summary = f"Facebook page “{chosen.get('name')}” connected"
        warn = ""
    else:
        accounts.set_creds("instagram", aid, {"IG_PAGE_ID": str(chosen["id"]),
                                              "IG_PAGE_TOKEN": chosen["access_token"]})
        summary = f"Instagram on page “{chosen.get('name')}” connected"
        warn = "" if creds.get("IG_PUBLIC_VIDEOS_BASE_URL") else (
            "Reels must be downloadable at a public HTTPS URL: set "
            "IG_PUBLIC_VIDEOS_BASE_URL to where your clips are served")
    return {"ok": True, "platform": platform, "account": aid,
            "page": str(chosen.get("id")), "summary": summary, "warn": warn,
            "renews": "page token renews from the 60-day user token until you revoke it"}


def connect(platform: str, account_id: str = "", page: str = "",
            open_browser: bool = True, timeout: float = TIMEOUT_S,
            redirect: str = REDIRECT) -> dict:
    if platform == "tiktok":
        return connect_tiktok(account_id, open_browser, timeout, redirect)
    return connect_meta(platform, account_id, page, open_browser, timeout, redirect)
