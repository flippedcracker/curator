"""Sign-in through Authelia (copied from BackScore, minus the per-user listening data).

When AUTH_MODE=authelia, every page and API call needs a signed-in session,
except /login, /api/me and the marker API (which takes an API key instead).

How sign-in works
-----------------
Authelia is only asked on /login (and silently by /api/me); after that the
browser carries Curator's own signed session cookie. Two ways:

Direct (AUTHELIA_URL set): the app itself asks Authelia who the visitor is,
by forwarding their browser cookies to Authelia's /api/authz/auth-request
endpoint, the same check a reverse proxy would make. Signed in: Authelia
answers with the Remote-* headers. Not signed in: the visitor is sent to the
Authelia portal and comes back to /login. No reverse proxy is needed, which
suits a Cloudflare Tunnel straight to the container. The identity comes from
Authelia's answer, never from the visitor's own request.

Behind a proxy (AUTHELIA_URL empty): the reverse proxy puts /login behind Authelia. After Authelia lets
someone through to /login, the proxy passes their identity in the Remote-User /
Remote-Name / Remote-Email / Remote-Groups headers. The app reads those headers
there and only there, and only when the request really came from a trusted
proxy (AUTH_TRUSTED_PROXIES), then gives the browser its own signed session
cookie. Every other request identifies the user by that cookie alone, so the
headers can't be forged by talking to the app directly.

"""

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

log = logging.getLogger("uvicorn.error")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
AUTH_MODE = os.environ.get("AUTH_MODE", "off").strip().lower()          # "authelia" or "off"
TRUSTED = [ipaddress.ip_network(n.strip(), strict=False)
           for n in os.environ.get("AUTH_TRUSTED_PROXIES", "").split(",") if n.strip()]
AUTHELIA_URL = os.environ.get("AUTHELIA_URL", "").strip().rstrip("/")     # how the app reaches Authelia, e.g. http://192.168.1.10:9091
PORTAL_URL = (os.environ.get("AUTHELIA_PORTAL_URL", "").strip().rstrip("/")  # what browsers open, e.g. https://auth.example.com
              or AUTHELIA_URL)
APP_URL = os.environ.get("APP_URL", "").strip().rstrip("/")              # public address of this app, e.g. https://curator.example.com
LOGOUT_URL = (os.environ.get("AUTH_LOGOUT_URL", "").strip()             # e.g. https://auth.example.com/logout
              or (PORTAL_URL + "/logout" if AUTHELIA_URL else ""))
ALLOWED_GROUPS = {g.strip() for g in os.environ.get("AUTH_ALLOWED_GROUPS", "").split(",") if g.strip()}
# Local development only: "Sign in" logs in as this user without asking Authelia. Never set it on a server.
DEV_USER = os.environ.get("DEV_LOGIN_USER", "").strip()
AUTHELIA_COOKIE = os.environ.get("AUTHELIA_COOKIE_NAME", "authelia_session")
H_USER = os.environ.get("AUTH_HEADER_USER", "Remote-User")
H_NAME = os.environ.get("AUTH_HEADER_NAME", "Remote-Name")
H_EMAIL = os.environ.get("AUTH_HEADER_EMAIL", "Remote-Email")
H_GROUPS = os.environ.get("AUTH_HEADER_GROUPS", "Remote-Groups")
COOKIE = "curator_session"
SESSION_DAYS = int(os.environ.get("AUTH_SESSION_DAYS", "90"))

router = APIRouter()
_db_lock = threading.Lock()
_db = None
_secret = b""


def enabled() -> bool:
    return AUTH_MODE == "authelia"


# ------------------------------------------------------------------ storage
def init():
    global _db, _secret
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _db = sqlite3.connect(DATA_DIR / "users.db", check_same_thread=False)
    _db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY, name TEXT, email TEXT, groups TEXT,
            created REAL, last_seen REAL);
    """)
    secret = os.environ.get("SESSION_SECRET", "").encode()
    if not secret:
        f = DATA_DIR / "session.key"
        if not f.exists():
            f.write_text(secrets.token_hex(32))
            f.chmod(0o600)
        secret = f.read_text().strip().encode()
    _secret = secret
    if enabled() and DEV_USER:
        log.warning("DEV_LOGIN_USER is set: anyone pressing Sign in becomes %r. For local testing only.", DEV_USER)
    elif enabled() and AUTHELIA_URL:
        log.info("Sign-in: asking Authelia at %s directly (portal %s).", AUTHELIA_URL, PORTAL_URL)
    elif enabled() and not TRUSTED:
        log.warning("AUTH_MODE=authelia but AUTH_TRUSTED_PROXIES is empty: sign-in is refused until it is set.")


def q(sql, args=(), one=False):
    with _db_lock:
        cur = _db.execute(sql, args)
        rows = cur.fetchall()
        _db.commit()
    return (rows[0] if rows else None) if one else rows


# ------------------------------------------------------------------ sessions
def _sign(payload: str) -> str:
    sig = hmac.new(_secret, payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + base64.urlsafe_b64encode(sig).decode()


def _unsign(token: str):
    try:
        p64, s64 = token.split(".", 1)
        payload = base64.urlsafe_b64decode(p64).decode()
        sig = base64.urlsafe_b64decode(s64)
    except Exception:
        return None
    if not hmac.compare_digest(sig, hmac.new(_secret, payload.encode(), hashlib.sha256).digest()):
        return None
    data = json.loads(payload)
    return data if data.get("exp", 0) > time.time() else None


def current_user(request: Request):
    """The signed-in username, or None. Only the session cookie counts here."""
    if not enabled():
        return None
    data = _unsign(request.cookies.get(COOKIE, ""))
    return data["u"] if data else None


def _require(request: Request) -> str:
    user = current_user(request)
    if not user:
        raise HTTPException(401, "Not signed in")
    return user


def _from_trusted_proxy(request: Request) -> bool:
    try:
        ip = ipaddress.ip_address(request.client.host)
    except (ValueError, AttributeError, TypeError):
        return False
    return any(ip in net for net in TRUSTED)


def _safe_next(nxt: str) -> str:
    # Only same-site paths, never another host.
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"


# ------------------------------------------------------------------ routes
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _public_base(request: Request) -> str:
    if APP_URL:
        return APP_URL
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _ask_authelia(request: Request, public_url: str):
    """Ask Authelia who owns this browser's session. Returns (status, headers)."""
    cookies = "; ".join(f"{k}={v}" for k, v in request.cookies.items() if k != COOKIE)
    client = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
    req = urllib.request.Request(AUTHELIA_URL + "/api/authz/auth-request", headers={
        "X-Original-Method": "GET",
        "X-Original-URL": public_url,
        "X-Forwarded-For": client,
        "Accept": "application/json",
        **({"Cookie": cookies} if cookies else {}),
    })
    try:
        with _opener.open(req, timeout=8) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers
    except (urllib.error.URLError, OSError) as e:
        log.warning("Couldn't reach Authelia at %s: %s", AUTHELIA_URL, e)
        return None, None


def _identity(request: Request, next: str):
    """(user, name, email, groups) of the signed-in visitor, or a Response to send instead."""
    if DEV_USER:
        return DEV_USER, DEV_USER.title(), f"{DEV_USER}@localhost", None
    if AUTHELIA_URL:
        public_login = f"{_public_base(request)}/login?next={quote(_safe_next(next), safe='')}"
        status, h = _ask_authelia(request, public_login)
        if status is None:
            raise HTTPException(502, f"Couldn't reach Authelia at {AUTHELIA_URL}. Check AUTHELIA_URL.")
        if status == 401:
            return RedirectResponse(f"{PORTAL_URL}/?rd={quote(public_login, safe='')}&rm=GET", 302)
        if status == 403:
            raise HTTPException(403, "Authelia says this account isn't allowed to use this app.")
        if status != 200:
            raise HTTPException(502, f"Authelia answered {status}. Is {AUTHELIA_URL} the right address?")
        user = (h.get(H_USER) or "").strip()
        if not user:
            raise HTTPException(500, "Authelia let the request through without a user. Its access_control "
                                     "probably has a bypass rule for /login; it needs one_factor or two_factor.")
        return user, h.get(H_NAME), h.get(H_EMAIL), h.get(H_GROUPS)
    if not TRUSTED:
        raise HTTPException(503, "Sign-in isn't set up yet: set AUTHELIA_URL (or AUTH_TRUSTED_PROXIES).")
    if not _from_trusted_proxy(request):
        raise HTTPException(403, "Sign-in must go through the reverse proxy (Authelia).")
    user = (request.headers.get(H_USER) or "").strip()
    if not user:
        raise HTTPException(401, "The proxy didn't pass a signed-in user. Is /login protected by Authelia?")
    hd = request.headers
    return user, hd.get(H_NAME), hd.get(H_EMAIL), hd.get(H_GROUPS)


def _save_user(user, name, email, groups):
    now = time.time()
    q("""INSERT INTO users (username, name, email, groups, created, last_seen) VALUES (?, ?, ?, ?, ?, ?)
         ON CONFLICT(username) DO UPDATE SET name=excluded.name, email=excluded.email,
         groups=excluded.groups, last_seen=excluded.last_seen""",
      (user, name, email, groups, now, now))


def _set_session_cookie(request: Request, resp, user):
    """Give the browser Curator's own signed session cookie."""
    secure = _public_base(request).startswith("https://")
    resp.set_cookie(COOKIE, _sign(json.dumps({"u": user, "exp": time.time() + SESSION_DAYS * 86400})),
                    max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure, path="/")


def _silent_identity(request: Request):
    """Direct mode only: if this browser already has an Authelia session, who it belongs to.
    Never redirects or raises; None means "not signed in to Authelia" (or Authelia unreachable)."""
    if not (enabled() and AUTHELIA_URL and request.cookies.get(AUTHELIA_COOKIE)):
        return None
    status, h = _ask_authelia(request, f"{_public_base(request)}/login")
    user = (h.get(H_USER) or "").strip() if status == 200 and h is not None else ""
    return (user, h.get(H_NAME), h.get(H_EMAIL), h.get(H_GROUPS)) if user else None


@router.get("/login")
def login(request: Request, next: str = "/"):
    if not enabled():
        return RedirectResponse("/", 303)
    who = _identity(request, next)
    if not isinstance(who, tuple):
        return who
    if not group_ok(who[3]):
        raise HTTPException(403, "Your account isn't in a group allowed to use Curator.")
    _save_user(*who)
    resp = RedirectResponse(_safe_next(next), 303)
    _set_session_cookie(request, resp, who[0])
    log.info("Signed in: %s", who[0])
    return resp


@router.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True, "logout_url": LOGOUT_URL or None})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@router.get("/api/me")
def me(request: Request):
    user = current_user(request)
    # Already signed in to Authelia (e.g. the whole site sits behind it): sign in automatically.
    who = None if user else _silent_identity(request)
    if who and not group_ok(who[3]):
        who = None
    if who:
        _save_user(*who)
        user = who[0]
    info = None
    if user:
        row = q("SELECT name, email FROM users WHERE username=?", (user,), one=True)
        if row is None:  # cookie for a user no longer in the database
            return {"auth": True, "user": None, "login": "/login"}
        info = {"username": user, "name": row[0] or user, "email": row[1]}
        q("UPDATE users SET last_seen=? WHERE username=?", (time.time(), user))
    resp = JSONResponse({"auth": enabled(), "user": info, "login": "/login" if enabled() else None})
    if who:
        _set_session_cookie(request, resp, user)
        log.info("Signed in automatically: %s", user)
    return resp



def group_ok(groups) -> bool:
    if not ALLOWED_GROUPS:
        return True
    have = {g.strip() for g in (groups or "").split(",") if g.strip()}
    return bool(have & ALLOWED_GROUPS)


def login_url(next_path: str = "/") -> str:
    return "/login?next=" + quote(next_path, safe="/")
