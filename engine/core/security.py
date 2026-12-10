"""Authentication and authorisation.

* Passwords: scrypt (n=2**15, r=8, p=1) with a per-user salt, compared in constant time.
* Sessions: 256-bit random token in an HttpOnly, SameSite=Strict cookie; only its SHA-256 is stored.
* CSRF: every state-changing request must echo the session's CSRF token in `X-CSRF-Token`
  (double-submit, bound to the session server-side).
* Roles: viewer < trader < admin. Live-trading arm/disarm and limit changes need admin.
* Rate limits: sliding windows per client IP (login is much stricter).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, WebSocket

from . import db

ROLES = {"viewer": 0, "trader": 1, "admin": 2}
SESSION_HOURS = float(os.environ.get("SESSION_HOURS", "12"))
COOKIE = "hq_session"


def hash_password(pw: str) -> str:
    if len(pw) < 12:
        raise ValueError("password must be at least 12 characters")
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, s, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(s), n=2 ** 15, r=8, p=1,
                             maxmem=64 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(got, base64.b64decode(h))
    except Exception:
        return False


def create_user(username: str, password: str, role: str = "viewer") -> int:
    if role not in ROLES:
        raise ValueError("bad role")
    if not username or len(username) > 64 or not username.replace("_", "").replace(".", "").isalnum():
        raise ValueError("bad username")
    return db.x("INSERT INTO users(username,pw_hash,role,created) VALUES(?,?,?,?)",
                (username, hash_password(password), role, time.time()))


def bootstrap_admin() -> str | None:
    """First start: create the admin from DASHBOARD_USERNAME / DASHBOARD_PASSWORD if no users exist."""
    if db.one("SELECT id FROM users LIMIT 1"):
        return None
    u, p = os.environ.get("DASHBOARD_USERNAME"), os.environ.get("DASHBOARD_PASSWORD")
    if not (u and p):
        return None
    create_user(u, p, "admin")
    db.audit("system", "bootstrap_admin", u)
    return u


# ---------------------------------------------------------------- sessions
def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def login(username: str, password: str, ip: str = "", ua: str = "") -> tuple[str, dict] | None:
    u = db.one("SELECT * FROM users WHERE username=? AND disabled=0", (username,))
    if not u or not verify_password(password, u["pw_hash"]):
        verify_password(password, "scrypt$AAAAAAAAAAAAAAAAAAAAAA==$AAAA")   # equalise timing for unknown users
        db.audit(username or "?", "login_failed", ip=ip)
        return None
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    now = time.time()
    db.x("INSERT INTO sessions(token_hash,user_id,csrf,created,expires,ip,ua) VALUES(?,?,?,?,?,?,?)",
         (_th(token), u["id"], csrf, now, now + SESSION_HOURS * 3600, ip, ua[:200]))
    db.x("DELETE FROM sessions WHERE expires<?", (now,))
    db.audit(username, "login", ip=ip)
    return token, {"username": u["username"], "role": u["role"], "csrf": csrf}


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    r = db.one("""SELECT s.csrf, s.expires, u.id, u.username, u.role FROM sessions s JOIN users u ON u.id=s.user_id
                  WHERE s.token_hash=? AND u.disabled=0""", (_th(token),))
    if not r or r["expires"] < time.time():
        return None
    return r


def logout(token: str | None) -> None:
    if token:
        db.x("DELETE FROM sessions WHERE token_hash=?", (_th(token),))


# ---------------------------------------------------------------- rate limiting
class RateLimiter:
    def __init__(self):
        self.hits: dict[tuple, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: tuple, limit: int, window: float) -> bool:
        now = time.time()
        with self.lock:
            dq = self.hits[key]
            while dq and dq[0] < now - window:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True


limiter = RateLimiter()


def client_ip(request) -> str:
    return (request.client.host if request.client else "?")


# ---------------------------------------------------------------- FastAPI dependencies
def current_user(request: Request) -> dict:
    u = session_user(request.cookies.get(COOKIE))
    if not u:
        raise HTTPException(401, "login required")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(sent, u["csrf"]):
            raise HTTPException(403, "CSRF token missing or wrong")
    if not limiter.allow(("api", client_ip(request)), 600, 60):
        raise HTTPException(429, "too many requests")
    return u


def need(role: str):
    def dep(request: Request) -> dict:
        u = current_user(request)
        if ROLES[u["role"]] < ROLES[role]:
            db.audit(u["username"], "forbidden", request.url.path, ip=client_ip(request))
            raise HTTPException(403, f"{role} role required")
        return u
    return dep


def ws_user(ws: WebSocket) -> dict | None:
    """WebSockets authenticate with the same session cookie; the Origin must be this host."""
    origin = ws.headers.get("origin")
    host = ws.headers.get("host")
    if origin and host and origin.split("://", 1)[-1] != host:
        return None
    return session_user(ws.cookies.get(COOKIE))


REDACT = ("key", "secret", "token", "password", "authorization", "cookie")


def redact(d):
    """Copy of a dict/list with anything credential-like masked, for logs and API output."""
    if isinstance(d, dict):
        return {k: ("***" if any(w in str(k).lower() for w in REDACT) else redact(v)) for k, v in d.items()}
    if isinstance(d, list):
        return [redact(v) for v in d]
    return d
