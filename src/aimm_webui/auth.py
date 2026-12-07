"""Who may use the web UI: sessions, CSRF tokens, the password, and reverse proxies.

On 127.0.0.1 (the default) the web UI asks for no password. Exposed on another address
(``--host``), it asks for one, unless a reverse proxy signs users in (``AIMM_WEBUI_AUTH``, see
``proxy_auth``):

- the username is ``AIMM_WEBUI_USERNAME`` (default ``admin``);
- the password is ``AIMM_WEBUI_PASSWORD``, or else the one in the password file
  (``webui-password`` next to the base config), which the web UI generates the first time.

Signing in (even without a password) gives a session cookie and a CSRF token; every request
that changes something must send the token back in the ``X-CSRF-Token`` header, which a page
of another site cannot do. Web sockets must come from a page of the web UI itself (their
``Origin``).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Tuple
from urllib.parse import urlparse

from .proxy_auth import ProxyAuth

SESSION_COOKIE = "aimm_session"
CSRF_COOKIE = "aimm_csrf"
CSRF_HEADER = "X-CSRF-Token"
SESSION_TTL = 8 * 60 * 60  # seconds
PASSWORD_FILE = "webui-password"
DEFAULT_USERNAME = "admin"
LOOPBACK = ("127.0.0.1", "localhost", "::1")

_LOCKOUT_THRESHOLD = 5
_LOCKOUT_WINDOW = 60  # seconds


def generate_password(length: int = 20) -> str:
    """A random password that is easy to type: groups of 4 letters and digits."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
    chars = "".join(secrets.choice(alphabet) for _ in range(length))
    return "-".join(chars[i : i + 4] for i in range(0, length, 4))


def password_from_file(path: Path) -> Tuple[str, bool]:
    """The password in ``path``, and whether it was generated (and written) just now.

    The file is readable by its owner only.
    """
    if path.is_file():
        password = path.read_text(encoding="utf-8").strip()
        if password:
            return password, False
    password = generate_password()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(password + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:  # e.g. Windows
        pass
    return password, True


@dataclass
class RateLimiter:
    """Failed sign-ins by client address, over a rolling window."""

    failures: Dict[str, Tuple[int, float]] = field(default_factory=dict)

    def record_failure(self: "RateLimiter", ip: str) -> None:
        now = time.time()
        count, first = self.failures.get(ip, (0, now))
        if now - first > _LOCKOUT_WINDOW:
            count, first = 0, now
        self.failures[ip] = (count + 1, first)

    def is_locked(self: "RateLimiter", ip: str) -> bool:
        entry = self.failures.get(ip)
        if entry is None:
            return False
        count, first = entry
        if time.time() - first > _LOCKOUT_WINDOW:
            del self.failures[ip]
            return False
        return count >= _LOCKOUT_THRESHOLD

    def reset(self: "RateLimiter", ip: str) -> None:
        self.failures.pop(ip, None)


class Sessions:
    """Signed session tokens: the user and when the session started, with an HMAC."""

    def __init__(self: "Sessions", secret: str | None = None) -> None:
        self._key = (secret or secrets.token_urlsafe(32)).encode()

    def _sign(self: "Sessions", text: str) -> str:
        return hmac.new(self._key, text.encode(), hashlib.sha256).hexdigest()

    def issue(self: "Sessions", user: str) -> Tuple[str, str]:
        """A session token, and a CSRF token, for ``user``."""
        text = f"{user}|{int(time.time())}"
        return f"{text}|{self._sign(text)}", secrets.token_urlsafe(32)

    def validate(self: "Sessions", token: str) -> str | None:
        """The user of a valid token that has not expired; None otherwise."""
        text, _, signature = token.rpartition("|")
        user, _, started = text.rpartition("|")
        if not user or not hmac.compare_digest(signature, self._sign(text)):
            return None
        try:
            if time.time() - int(started) > SESSION_TTL:
                return None
        except ValueError:
            return None
        return user


@dataclass
class Auth:
    """How this web UI signs users in."""

    # on a non-loopback address
    exposed: bool = False
    # the password and its user, when the web UI asks for one
    username: str | None = None
    password: str | None = None
    # where the password is kept, if in a file, and whether it was generated just now
    password_file: Path | None = None
    generated: bool = False
    # a reverse proxy that signs users in, instead of the password
    proxy: ProxyAuth | None = None

    @property
    def needs_password(self: "Auth") -> bool:
        return self.exposed and self.proxy is None

    def check_password(self: "Auth", username: str, password: str) -> bool:
        return (
            self.username is not None
            and self.password is not None
            and hmac.compare_digest(username.encode(), self.username.encode())
            and hmac.compare_digest(password.encode(), self.password.encode())
        )


def resolve_auth(host: str, base: Path, environ: Mapping[str, str] | None = None) -> Auth:
    """How a web UI on ``host``, for the base config ``base``, signs users in.

    Raises ValueError for a wrong ``AIMM_WEBUI_AUTH`` setting.
    """
    environ = os.environ if environ is None else environ
    proxy = ProxyAuth.from_environment(environ)  # checked even on loopback: a setup error
    if host in LOOPBACK:
        return Auth()
    if proxy is not None:
        return Auth(exposed=True, proxy=proxy)
    auth = Auth(exposed=True, username=environ.get("AIMM_WEBUI_USERNAME") or DEFAULT_USERNAME)
    if environ.get("AIMM_WEBUI_PASSWORD"):
        auth.password = environ["AIMM_WEBUI_PASSWORD"]
    else:
        auth.password_file = base.parent / PASSWORD_FILE
        auth.password, auth.generated = password_from_file(auth.password_file)
    return auth


def _host_port(host: str, default_port: int) -> Tuple[str, int]:
    """The host and port of a Host header."""
    parsed = urlparse(f"//{host}")
    if parsed.hostname is None:
        return "", default_port
    try:
        port = parsed.port
    except ValueError:
        return "", default_port
    return parsed.hostname.rstrip(".").lower(), port or default_port


def origin_matches_host(origin: str | None, host: str | None) -> bool:
    """Whether a web socket's Origin is the web UI that the request is sent to."""
    if not origin or not host:
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or parsed.hostname is None:
        return False
    try:
        origin_port = parsed.port
    except ValueError:
        return False
    default_port = 443 if parsed.scheme == "https" else 80
    request_host, request_port = _host_port(host, default_port)
    return (
        parsed.hostname.rstrip(".").lower() == request_host
        and (origin_port or default_port) == request_port
    )
