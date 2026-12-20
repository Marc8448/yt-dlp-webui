"""Authentication: none, built-in login page (password) or trusted reverse proxy (SSO)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import threading
import time

from fastapi import Request

from .config import Settings

COOKIE = "ytdlp_session"
# Reachable without a session in password mode (login page and what it needs).
PUBLIC_PATHS = {"/api/health", "/api/login", "/api/me", "/login", "/login.html", "/login.js",
                "/app.css", "/favicon.svg"}
MAX_FAILS = 10
FAIL_WINDOW = 15 * 60


class Auth:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        secret = settings.session_secret or secrets.token_hex(32)
        # Mixing in the password makes all sessions invalid when the password changes.
        self._key = hashlib.sha256(f"{secret}\0{settings.auth_password}".encode()).digest()
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- sessions
    def make_token(self, user: str) -> str:
        expires = int(time.time()) + self.settings.session_days * 86400
        payload = base64.urlsafe_b64encode(f"{user}\0{expires}".encode()).decode().rstrip("=")
        return f"{payload}.{self._sign(payload)}"

    def read_token(self, token: str) -> str | None:
        payload, _, sig = token.partition(".")
        if not payload or not hmac.compare_digest(sig, self._sign(payload)):
            return None
        try:
            user, _, expires = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode().partition("\0")
            if int(expires) < time.time():
                return None
        except (ValueError, binascii.Error, UnicodeDecodeError):
            return None
        return user if user == self.settings.auth_username else None

    def _sign(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()

    # ---------------------------------------------------------------- credentials
    def check_password(self, user: str, password: str) -> bool:
        ok_user = secrets.compare_digest(user.encode(), self.settings.auth_username.encode())
        ok_pass = secrets.compare_digest(password.encode(), self.settings.auth_password.encode())
        return ok_user & ok_pass

    def check_basic(self, header: str) -> str | None:
        """HTTP basic auth, kept for scripts and API clients."""
        scheme, _, encoded = header.partition(" ")
        if scheme.lower() != "basic" or not encoded:
            return None
        try:
            user, _, password = base64.b64decode(encoded).decode("utf-8").partition(":")
        except (binascii.Error, UnicodeDecodeError):
            return None
        return user if self.check_password(user, password) else None

    # ---------------------------------------------------------------- brute force protection
    def blocked(self, client: str) -> bool:
        now = time.time()
        with self._lock:
            fails = [t for t in self._fails.get(client, []) if now - t < FAIL_WINDOW]
            self._fails[client] = fails
            return len(fails) >= MAX_FAILS

    def record_fail(self, client: str) -> None:
        with self._lock:
            self._fails.setdefault(client, []).append(time.time())

    def reset_fails(self, client: str) -> None:
        with self._lock:
            self._fails.pop(client, None)

    # ---------------------------------------------------------------- request
    def user(self, request: Request) -> str | None:
        """Who is making this request? None = not logged in (password mode only)."""
        mode = self.settings.mode
        if mode == "none":
            return ""
        if mode == "proxy":
            return request.headers.get(self.settings.proxy_user_header, "")
        token = request.cookies.get(COOKIE)
        if token:
            user = self.read_token(token)
            if user:
                return user
        return self.check_basic(request.headers.get("authorization", ""))
