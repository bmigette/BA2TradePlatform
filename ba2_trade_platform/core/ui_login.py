"""The web UI's login: one password per instance (per DB), a signed cookie, no users, no roles.

This module holds the rules; ``ui/login.py`` holds the pages and the ASGI middleware that enforces them.

Two ``AppSetting`` rows, deliberately NOT declared in ``core/app_settings.py`` (a declared setting is shown on
the Settings page):

* ``PASSWORD_KEY``: ``scrypt$n$r$p$salt$hash`` (base64). Missing row = no password yet = the setup page.
* ``SIGNING_KEY``: 32 random bytes, generated once per DB. It signs the login cookie and, through a derived key,
  NiceGUI's own session cookie.

Their names carry a word the management API's scrubber redacts, and none of the words by which the test
platform's "import keys from the trade app" picks the rows it copies.

The cookie is ``v1.<issued>.<session id>.<mac>``. The MAC key is derived from the signing key, the port AND the
stored password hash, so a new password (its salt is random) invalidates every cookie without any bookkeeping.

While no password is stored, a one-time SETUP CODE exists in memory: whoever is not on the PC itself must type it to
choose the first password, or the first device on the network to open the page would own the instance.
"""
import base64
import hashlib
import hmac
import math
import secrets
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Callable, Dict, NamedTuple, Optional, Tuple

from ..logger import logger

PASSWORD_KEY = "ui_login_password_scrypt"
SIGNING_KEY = "ui_login_cookie_hmac"
#: Skipped by everything that exports, imports or copies app settings. A new key keeps the ``ui_login_`` prefix:
#: the stand-alone copy scripts, which cannot import this module, skip the rows by it.
UI_LOGIN_KEYS = (PASSWORD_KEY, SIGNING_KEY)

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256
COOKIE_MAX_AGE = 90 * 86400
#: A cookie older than this is re-issued on the next page load.
RENEW_AFTER = 86400
#: Clock steps backwards by more than this make a cookie "from the future": refused.
CLOCK_TOLERANCE = 3600
#: How long the running app may use the two rows without re-reading them: a ``--reset-ui-password`` from another
#: process takes effect within this delay.
STATE_TTL_SECONDS = 3.0

MAX_FAILURES = 5
BLOCK_SECONDS = 60
#: A failure count untouched for this long is forgotten.
FAILURE_MEMORY_SECONDS = 3600

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 15, 8, 1


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    # NFKC: the same accented letter typed on a phone and on a PC can differ in code points.
    text = unicodedata.normalize("NFKC", password).encode("utf-8")
    return hashlib.scrypt(text, salt=salt, n=n, r=r, p=p, maxmem=256 * n * r * p, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def password_matches(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            raise ValueError("unknown scheme")
        candidate = _scrypt(password, base64.urlsafe_b64decode(salt), int(n), int(r), int(p))
        return hmac.compare_digest(candidate, base64.urlsafe_b64decode(digest))
    except (ValueError, OverflowError, MemoryError):      # never the stored value in the log
        logger.error("The stored UI password hash is unreadable: every login is refused. "
                     "Clear it with --reset-ui-password.")
        return False


def password_problem(password: str) -> Optional[str]:
    """Why ``password`` cannot be used as a new password, or None."""
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"The password must have at least {MIN_PASSWORD_LENGTH} characters."
    if len(password) > MAX_PASSWORD_LENGTH:
        return f"The password must have at most {MAX_PASSWORD_LENGTH} characters."
    return None


class LoginStoreError(RuntimeError):
    """A login row could not be written. Carries the reason, never the value."""


class _State(NamedTuple):
    password_hash: Optional[str]
    signing_key: str


class Claims(NamedTuple):
    issued: int
    session_id: str


class UiLogin:
    """The login of one running instance. Thread-safe; every method but ``check_token`` on a warm cache may
    touch the DB (call them off the event loop)."""

    def __init__(self, port: int, clock: Callable[[], float] = time.time):
        self.port = port
        #: Browsers share cookies between the ports of one host, so the name carries the port.
        self.cookie_name = f"ba2_login_{port}"
        self._clock = clock
        self._lock = threading.Lock()
        self._state: Optional[_State] = None
        self._cached_until = 0.0
        self._generation = 0
        self._revoked: Dict[str, int] = {}
        #: 8 digits while no password is stored, else None. Never stored in the DB.
        self.setup_code: Optional[str] = None

    # --- the two rows ---------------------------------------------------------------------------------------------

    def state_is_cached(self) -> bool:
        return self._state is not None and time.monotonic() < self._cached_until

    def state(self, fresh: bool = False) -> _State:
        cached = self._state
        if not fresh and cached is not None and time.monotonic() < self._cached_until:
            return cached
        generation = self._generation
        rows = _read_rows()
        signing_key = rows[SIGNING_KEY] if SIGNING_KEY in rows else None
        if not signing_key:
            signing_key = self._create_signing_key()
        state = _State(password_hash=(rows[PASSWORD_KEY] if PASSWORD_KEY in rows else None) or None,
                       signing_key=signing_key)
        new_code = None
        with self._lock:
            if generation == self._generation:          # no password change while reading
                self._state, self._cached_until = state, time.monotonic() + STATE_TTL_SECONDS
                if state.password_hash is not None:
                    self.setup_code = None
                elif self.setup_code is None:           # at start, and after a reset from another process
                    self.setup_code = new_code = f"{secrets.randbelow(10 ** 8):08d}"
        if new_code is not None:
            self._announce_setup_code(new_code)
        return state

    def _announce_setup_code(self, code: str) -> None:
        line = "=" * 78
        print(f"{line}\n"
              f" BA2 Trade Platform, port {self.port}: no web UI password is set yet.\n"
              f" On this PC: open http://localhost:{self.port} and choose one. No code is needed.\n"
              f" From another device: open the page there and type the setup code {code}\n"
              f"{line}", flush=True)
        logger.warning(f"UI login: no password is set yet. Choose the first password on this PC at "
                       f"http://localhost:{self.port}, or from another device with the one-time setup code {code}")

    def check_setup_code(self, typed: str) -> bool:
        code = self.setup_code
        return code is not None and hmac.compare_digest("".join(typed.split()).encode("utf-8"), code.encode("utf-8"))

    def _create_signing_key(self) -> str:
        with self._lock:
            rows = _read_rows()                         # another thread may have been first
            if SIGNING_KEY in rows and rows[SIGNING_KEY]:
                return rows[SIGNING_KEY]
            value = secrets.token_urlsafe(32)
            _write_row(SIGNING_KEY, value)
            logger.info("UI login: cookie signing key generated for this database")
            return value

    def has_password(self) -> bool:
        return self.state().password_hash is not None

    def set_password(self, password: str) -> None:
        problem = password_problem(password)
        if problem is not None:
            raise ValueError(problem)
        _write_row(PASSWORD_KEY, hash_password(password))
        with self._lock:
            self._generation += 1
            self._state, self._cached_until = None, 0.0
            self.setup_code = None
        logger.info("UI login: password set; every existing login cookie of this instance is now invalid")

    def verify_password(self, password: str) -> bool:
        stored = self.state(fresh=True).password_hash
        if stored is None or not password or len(password) > MAX_PASSWORD_LENGTH:
            return False
        return password_matches(password, stored)

    def storage_secret(self) -> str:
        """The secret of NiceGUI's own session cookie: derived, so neither use can forge the other."""
        key = self.state().signing_key.encode("utf-8")
        return hmac.new(key, b"nicegui-session", hashlib.sha256).hexdigest()

    # --- the cookie -----------------------------------------------------------------------------------------------

    def _mac(self, state: _State, issued: str, session_id: str) -> str:
        context = f"ui-login|{self.port}|{state.password_hash}".encode("utf-8")
        key = hmac.new(state.signing_key.encode("utf-8"), context, hashlib.sha256).digest()
        return hmac.new(key, f"v1.{issued}.{session_id}".encode("utf-8"), hashlib.sha256).hexdigest()

    def issue_token(self, session_id: Optional[str] = None) -> str:
        """A new cookie value; ``session_id`` keeps the session of a renewed cookie."""
        state = self.state()
        if state.password_hash is None:
            raise ValueError("No UI password is set: there is nothing to log in to")
        issued = str(int(self._clock()))
        session_id = session_id or secrets.token_urlsafe(16)
        return f"v1.{issued}.{session_id}.{self._mac(state, issued, session_id)}"

    def check_token(self, token: str) -> Optional[Claims]:
        """The claims of a valid cookie value, else None."""
        state = self.state()
        parts = token.split(".")
        if state.password_hash is None or len(parts) != 4 or not token.isascii():
            return None
        version, issued, session_id, mac = parts
        if version != "v1" or not issued.isdigit() or len(issued) > 12 or not session_id:
            return None
        if not hmac.compare_digest(mac, self._mac(state, issued, session_id)):
            return None
        age = self._clock() - int(issued)
        if age > COOKIE_MAX_AGE or age < -CLOCK_TOLERANCE or session_id in self._revoked:
            return None
        return Claims(issued=int(issued), session_id=session_id)

    def needs_renewal(self, claims: Claims) -> bool:
        return self._clock() - claims.issued > RENEW_AFTER

    def revoke(self, claims: Claims) -> None:
        """Log out: refuse this session from now on (its open pages included). In memory: the browser drops the
        cookie anyway, so after a restart only a COPY of the cookie would work again; a new password ends that."""
        now = int(self._clock())
        with self._lock:
            self._revoked = {s: t for s, t in self._revoked.items() if now - t <= COOKIE_MAX_AGE}
            self._revoked[claims.session_id] = now


class AttemptLimiter:
    """After ``MAX_FAILURES`` wrong passwords (or setup codes) from one address, that address is refused for
    ``BLOCK_SECONDS``.

    REVISIT IF THE SERVER IS EVER BOUND TO IPv6 (today it listens on 0.0.0.0, IPv4 only): one IPv6 client owns a
    whole /64 and can use a new address for every guess, so the key would have to be the /64 prefix."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._entries: Dict[str, Tuple[int, float, float]] = {}      # address -> failures, blocked until, last

    def seconds_blocked(self, address: str) -> int:
        entry = self._entries.get(address)
        return 0 if entry is None else max(0, math.ceil(entry[1] - self._clock()))

    def record_failure(self, address: str) -> bool:
        """Count one wrong password; True when it blocks the address."""
        now = self._clock()
        self._entries = {a: e for a, e in self._entries.items() if now - e[2] < FAILURE_MEMORY_SECONDS}
        failures = self._entries[address][0] + 1 if address in self._entries else 1
        blocked = failures >= MAX_FAILURES
        self._entries[address] = (0, now + BLOCK_SECONDS, now) if blocked else (failures, 0.0, now)
        return blocked

    def clear(self, address: str) -> None:
        self._entries.pop(address, None)


def _read_rows() -> Dict[str, Optional[str]]:
    from sqlmodel import select

    from .db import get_db
    from .models import AppSetting
    with get_db() as session:
        return {row.key: row.value_str
                for row in session.exec(select(AppSetting).where(AppSetting.key.in_(UI_LOGIN_KEYS))).all()}


def _write_row(key: str, value: str) -> None:
    """Not ``add_instance`` / ``update_instance``: they log a failure with the SQLAlchemy error, which prints the
    statement's parameters, here the password hash or the signing key. Same write lock; the error raised instead
    says what went wrong and drops the original from the traceback."""
    from ba2_common.core.db import _db_write_lock, get_engine
    from sqlmodel import Session, select

    from .models import AppSetting
    reason = None
    try:
        with _db_write_lock, Session(get_engine()) as session:
            row = session.exec(select(AppSetting).where(AppSetting.key == key)).first()
            if row is None:
                row = AppSetting(key=key, value_str=value)
            row.value_str = value
            session.add(row)
            session.commit()
    except Exception as exc:  # noqa: BLE001 -- re-raised below without the statement
        driver_error = getattr(exc, "orig", None)            # sqlite's own message: no parameters in it
        reason = type(exc).__name__ if driver_error is None else f"{type(exc).__name__}: {driver_error}"
    if reason is not None:                                   # outside the handler: no __context__ either
        raise LoginStoreError(f"could not write {key}: {reason}")


def reset_ui_password(db_file: str) -> int:
    """``ba2-trade --reset-ui-password``: delete the stored password of ``db_file``. Returns the exit code.

    Plain sqlite3 on purpose: no engine, no log folder, no seam. Nothing of the platform starts, and a mistyped
    path is an error instead of a new empty database."""
    path = Path(db_file).expanduser().resolve()
    if not path.is_file():
        print(f"No database at {path}: nothing was changed. Pass this instance's --db-file.")
        return 2
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=30)
        try:
            with con:
                removed = con.execute("DELETE FROM appsetting WHERE key = ?", (PASSWORD_KEY,)).rowcount
        finally:
            con.close()
    except sqlite3.Error as exc:
        print(f"Could not reset the UI password in {path}: {exc}")
        return 1
    print(f"UI password {'cleared' if removed else 'was not set'} in {path}. "
          "The next visit of the web UI shows the setup page (no restart needed): on this PC choose a new password "
          "at once; from another device it asks for the setup code shown in the app's window and its log.")
    return 0
