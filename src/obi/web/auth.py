"""The web workspace's sign-in (feature 142): one shared password, one signed cookie.

When ``[web] password`` is set, every route but the liveness probe and the sign-in page needs
proof of it, because the workspace serves device configs and the audit trail. The proof is
``<expiry>.<hmac>`` in an ``HttpOnly; Secure; SameSite=Strict`` cookie. Its key derives from the
password and a per-host random salt, so a sign-in survives a server restart and dies when the
password changes. No server-side session list exists to lose or leak.

With no password configured there is no sign-in: anyone who can reach the server is served, as
before 142. Cross-site requests are refused either way.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import secrets
import threading
import time
from collections.abc import Callable
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

COOKIE_NAME = "obi_web"
SESSION_TTL_S = 30 * 24 * 60 * 60
#: Wrong passwords tolerated before attempts are refused for a growing while.
FREE_ATTEMPTS = 5
MAX_LOCKOUT_S = 300.0
#: A sign-in body is one short form field.
MAX_LOGIN_BODY_BYTES = 4096


class Headers(Protocol):
    """The one thing needed of request headers: the stdlib message and a plain dict both fit."""

    def get(self, key: str, /) -> str | None: ...


class WebAuth:
    """Issues and checks sign-ins for one server. Thread-safe (the server is threaded)."""

    def __init__(
        self,
        password: str | None,
        state_dir: Path,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._locked_until = 0.0
        self._salt = _load_salt(state_dir / "auth-salt") if password else b""
        self._key = self._derive(password) if password else None

    @property
    def configured(self) -> bool:
        return self._key is not None

    def _derive(self, password: str) -> bytes:
        return hashlib.scrypt(password.encode(), salt=self._salt, n=2**14, r=8, p=1, dklen=32)

    def lockout_s(self) -> float:
        """Seconds until another password may be tried (0 when one may be tried now)."""

        with self._lock:
            return max(0.0, self._locked_until - self._clock())

    def check_password(self, attempt: str) -> bool:
        """Constant-time compare; repeated failures lock further attempts out for a while."""

        if self._key is None or self.lockout_s() > 0:
            return False
        good = hmac.compare_digest(self._derive(attempt), self._key)
        with self._lock:
            if good:
                self._failures = 0
                self._locked_until = 0.0
            else:
                self._failures += 1
                over = self._failures - FREE_ATTEMPTS
                if over >= 0:
                    self._locked_until = self._clock() + min(MAX_LOCKOUT_S, 2.0 ** min(over + 1, 9))
        return good

    def issue_cookie(self) -> str:
        """The ``Set-Cookie`` value for a fresh sign-in."""

        expiry = str(int(self._clock()) + SESSION_TTL_S)
        return (
            f"{COOKIE_NAME}={expiry}.{self._sign(expiry)}; Max-Age={SESSION_TTL_S}; "
            "Path=/; HttpOnly; Secure; SameSite=Strict"
        )

    def _sign(self, expiry: str) -> str:
        assert self._key is not None
        return hmac.new(self._key, expiry.encode(), hashlib.sha256).hexdigest()

    def allows(self, headers: Headers) -> bool:
        """True when this request may see anything beyond the sign-in page."""

        if self._key is None:
            return True
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(headers.get("Cookie") or "")
        except CookieError:
            return False
        morsel = jar.get(COOKIE_NAME)
        if morsel is None:
            return False
        expiry, _, signature = morsel.value.partition(".")
        if not (expiry.isascii() and expiry.isdigit() and signature.isascii()):
            return False
        return hmac.compare_digest(signature, self._sign(expiry)) and int(expiry) > self._clock()


def _load_salt(path: Path) -> bytes:
    """The per-host random salt, created 0600 on first use."""

    try:
        salt = path.read_bytes()
        if len(salt) >= 16:
            return salt
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_bytes(32)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(salt)
    os.replace(tmp, path)
    return salt


def is_cross_site(headers: Headers) -> bool:
    """True when a browser says another site originated this request.

    Browsers always attach ``Origin`` to a cross-site POST. A client that sends neither header
    is not a browser, so it carries no ambient sign-in to abuse.
    """

    if (headers.get("Sec-Fetch-Site") or "").lower() in ("cross-site", "same-site"):
        return True
    origin = headers.get("Origin")
    if origin is None:
        return False
    return urlsplit(origin).netloc.lower() != (headers.get("Host") or "").lower()


def login_page(message: str = "", page: str = "") -> bytes:
    """The sign-in page, self-contained. ``page`` is the query of the page to return to."""

    note = f'<p role="alert">{html.escape(message)}</p>' if message else ""
    body = (
        f'<form method="post" action="/login{html.escape(page)}">'
        '<label for="password">Password</label>'
        '<input id="password" name="password" type="password" '
        'autocomplete="current-password" autofocus required>'
        f"<button>Sign in</button>{note}</form>"
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>obi: sign in</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin: 0; min-height: 100vh; display: grid; place-content: center; padding: 1rem;
  background: #111318; color: #d8dee9; font: 1rem ui-monospace, Menlo, Consolas, monospace; }}
main {{ max-width: 24rem; }} h1 {{ font-size: 1.25rem; }} form {{ display: grid; gap: .75rem; }}
input, button {{ font: inherit; padding: .7rem; border-radius: 4px; border: 1px solid #2c313c;
  background: #1b1e26; color: inherit; }}
button {{ background: #60a5fa; color: #111318; border: 0; cursor: pointer; }}
[role=alert] {{ color: #f59e0b; margin: 0; }}
</style></head><body><main><h1>obi</h1>{body}</main></body></html>""".encode()
