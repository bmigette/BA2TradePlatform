"""Password storage, cookie signing, brute-force limiter and reset of the UI login (core/ui_login.py).

Passwords here are BUILT at runtime (``pw``): no literal of this file is, or looks like, a credential."""
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlmodel import Session, select

from ba2_trade_platform.core import ui_login
from ba2_trade_platform.core.db import get_db
from ba2_trade_platform.core.models import AppSetting
from ba2_trade_platform.core.ui_login import AttemptLimiter, UiLogin

pytestmark = pytest.mark.api_db
REPO_ROOT = Path(__file__).resolve().parents[1]


def pw(tag: str = "a") -> str:
    return "-".join(["fake", tag, "x" * 6])


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def rows():
    with get_db() as session:
        return {r.key: r.value_str for r in session.exec(select(AppSetting)).all()}


# --- password -----------------------------------------------------------------------------------------------------

def test_the_password_is_stored_as_a_salted_scrypt_hash_only():
    login = UiLogin(8099)
    login.set_password(pw())
    stored = rows()[ui_login.PASSWORD_KEY]
    assert stored.startswith("scrypt$")
    assert all(pw() not in (value or "") for value in rows().values())
    first = stored
    login.set_password(pw())
    assert rows()[ui_login.PASSWORD_KEY] != first, "same password, same hash: the salt is not random"


def test_verify_accepts_the_password_and_nothing_else():
    login = UiLogin(8099)
    assert login.verify_password(pw()) is False, "no password stored: nothing verifies"
    login.set_password(pw())
    assert login.verify_password(pw()) is True
    assert login.verify_password(pw("b")) is False
    assert login.verify_password("") is False


@pytest.mark.parametrize("stored", ["garbage", "scrypt$1$2", "scrypt$x$8$1$AA$AA", "md5$1$1$1$AA$AA"])
def test_a_malformed_stored_hash_refuses_everything_and_is_not_a_missing_password(stored):
    login = UiLogin(8099)
    login.set_password(pw())
    with get_db() as session:
        row = session.exec(select(AppSetting).where(AppSetting.key == ui_login.PASSWORD_KEY)).first()
        row.value_str = stored
        session.add(row)
        session.commit()
    fresh = UiLogin(8099)
    assert fresh.has_password() is True, "falling back to the setup page would let anyone set a new password"
    assert fresh.verify_password(pw()) is False


@pytest.mark.parametrize("password,ok", [("x" * 7, False), ("x" * 8, True), ("x" * 5000, False)])
def test_password_length_rule(password, ok):
    login = UiLogin(8099)
    if ok:
        login.set_password(password)
        assert login.has_password()
    else:
        with pytest.raises(ValueError):
            login.set_password(password)
        assert not login.has_password()


def test_the_password_is_never_logged(monkeypatch):
    lines = []
    from ba2_trade_platform.logger import logger
    from ba2_common.logger import logger as common_logger
    for log in (logger, common_logger):
        for level in ("debug", "info", "warning", "error"):
            monkeypatch.setattr(log, level, lambda msg, *a, **k: lines.append(str(msg)))
    login = UiLogin(8099)
    login.set_password(pw())
    login.verify_password(pw("b"))
    secret = rows()[ui_login.SIGNING_KEY]
    stored = rows()[ui_login.PASSWORD_KEY]
    assert lines, "the setup itself is worth a log line"
    assert not [line for line in lines if pw() in line or pw("b") in line or secret in line or stored in line]


def test_a_failed_write_never_logs_or_raises_the_value(caplog):
    """SQLAlchemy errors print the statement's parameters, and the shared DB helpers log those errors."""
    import logging
    import traceback
    from sqlalchemy import text

    from ba2_common.core.db import get_engine
    from ba2_common.logger import logger as common_logger
    from ba2_trade_platform.logger import logger
    login = UiLogin(8099)
    login.set_password(pw())
    old = rows()
    with get_engine().begin() as con:
        for event in ("INSERT", "UPDATE"):
            con.execute(text(f"CREATE TRIGGER refuse_{event} BEFORE {event} ON appsetting "
                             "BEGIN SELECT RAISE(ABORT, 'the disk said no'); END"))
    seen = []

    class Catch(logging.Handler):
        def emit(self, record):
            seen.append(logging.Formatter().format(record))
    catch = Catch(level=logging.DEBUG)
    written = []
    real_hash = ui_login.hash_password
    loggers = (logger, common_logger, logging.getLogger())
    for log in loggers:
        log.addHandler(catch)
    try:
        ui_login.hash_password = lambda p: written.append(real_hash(p)) or written[-1]
        for key in ui_login.UI_LOGIN_KEYS:
            with pytest.raises(ui_login.LoginStoreError) as failed:
                login.set_password(pw("b")) if key == ui_login.PASSWORD_KEY else ui_login._write_row(key, "k" * 43)
            logger.error("as a caller would log it", exc_info=failed.value)
            seen.append("".join(traceback.format_exception(failed.value)))
            assert "the disk said no" in str(failed.value), "the reason itself is worth keeping"
    finally:
        ui_login.hash_password = real_hash
        for log in loggers:
            log.removeHandler(catch)
    text_seen = "\n".join(seen)
    assert written and written[0] not in text_seen and "k" * 43 not in text_seen and pw("b") not in text_seen
    assert "scrypt$" not in text_seen
    assert rows() == old


# --- signing secret -----------------------------------------------------------------------------------------------

def test_the_signing_secret_is_random_and_generated_once_per_db():
    first = UiLogin(8099).storage_secret()
    assert UiLogin(8099).storage_secret() == first
    secret = rows()[ui_login.SIGNING_KEY]
    assert len(secret) >= 43                                    # 32 random bytes
    with get_db() as session:
        session.delete(session.exec(select(AppSetting).where(AppSetting.key == ui_login.SIGNING_KEY)).first())
        session.commit()
    assert UiLogin(8099).storage_secret() != first


def test_the_hard_coded_storage_secret_is_gone():
    import ba2_trade_platform.config as config
    assert not hasattr(config, "STORAGE_SECRET")
    main_text = (REPO_ROOT / "ba2_trade_platform" / "ui" / "main.py").read_text(encoding="utf-8")
    assert "STORAGE_SECRET" not in main_text


# --- cookie -------------------------------------------------------------------------------------------------------

def test_cookie_round_trip_and_tampering():
    login = UiLogin(8099)
    login.set_password(pw())
    token = login.issue_token()
    assert login.check_token(token) is not None
    version, issued, sid, mac = token.split(".")
    forged = [
        "", "x", "....", f"{version}.{issued}.{sid}.", f"{version}.{int(issued) + 1}.{sid}.{mac}",
        f"{version}.{issued}.{sid}x.{mac}", f"{version}.{issued}.{sid}.{'0' * len(mac)}",
        f"v9.{issued}.{sid}.{mac}", token + "0", f"{version}.nan.{sid}.{mac}", f"{version}.١.{sid}.١",
    ]
    assert [t for t in forged if login.check_token(t) is not None] == []


def test_cookie_expires_after_90_days_and_asks_for_renewal_after_one():
    clock = Clock()
    login = UiLogin(8099, clock=clock)
    login.set_password(pw())
    token = login.issue_token()
    assert login.needs_renewal(login.check_token(token)) is False
    clock.now += 2 * 86400
    assert login.needs_renewal(login.check_token(token)) is True
    clock.now += 87 * 86400
    assert login.check_token(token) is not None
    clock.now += 2 * 86400
    assert login.check_token(token) is None


def test_a_cookie_from_the_future_is_refused():
    clock = Clock()
    login = UiLogin(8099, clock=clock)
    login.set_password(pw())
    token = login.issue_token()
    clock.now -= 7200
    assert login.check_token(token) is None


def test_changing_the_password_invalidates_every_cookie_even_to_the_same_password():
    login = UiLogin(8099)
    login.set_password(pw())
    token = login.issue_token()
    login.set_password(pw())
    assert login.check_token(token) is None


def test_a_cookie_of_another_instance_is_refused():
    login = UiLogin(8099)
    login.set_password(pw())
    other = UiLogin(8098)                       # same DB (secret and password), another port
    assert other.cookie_name != login.cookie_name
    assert "8098" in other.cookie_name and "8099" in login.cookie_name
    assert login.check_token(other.issue_token()) is None


def test_no_cookie_can_be_issued_or_accepted_without_a_password():
    login = UiLogin(8099)
    login.set_password(pw())
    token = login.issue_token()
    with get_db() as session:
        session.delete(session.exec(select(AppSetting).where(AppSetting.key == ui_login.PASSWORD_KEY)).first())
        session.commit()
    fresh = UiLogin(8099)
    assert fresh.check_token(token) is None
    with pytest.raises(ValueError):
        fresh.issue_token()


def test_logging_out_revokes_that_session_only():
    login = UiLogin(8099)
    login.set_password(pw())
    mine, other = login.issue_token(), login.issue_token()
    login.revoke(login.check_token(mine))
    assert login.check_token(mine) is None
    assert login.check_token(other) is not None


# --- limiter ------------------------------------------------------------------------------------------------------

def test_five_wrong_attempts_block_the_address_for_a_minute():
    clock = Clock()
    limiter = AttemptLimiter(clock=clock)
    assert [limiter.record_failure("10.0.0.7") for _ in range(5)] == [False] * 4 + [True]
    assert limiter.seconds_blocked("10.0.0.7") == 60
    assert limiter.seconds_blocked("10.0.0.8") == 0
    clock.now += 59
    assert limiter.seconds_blocked("10.0.0.7") == 1
    clock.now += 2
    assert limiter.seconds_blocked("10.0.0.7") == 0
    assert limiter.record_failure("10.0.0.7") is False, "a fresh count after the pause"


def test_a_success_clears_the_count():
    limiter = AttemptLimiter(clock=Clock())
    for _ in range(4):
        limiter.record_failure("10.0.0.7")
    limiter.clear("10.0.0.7")
    assert limiter.record_failure("10.0.0.7") is False


def test_the_limiter_does_not_grow_without_bound():
    clock = Clock()
    limiter = AttemptLimiter(clock=clock)
    for n in range(500):
        limiter.record_failure(f"fe80::{n:x}")
    clock.now += 7200
    limiter.record_failure("10.0.0.7")
    assert len(limiter._entries) == 1


# --- where the rows could leak ------------------------------------------------------------------------------------

def _function_of(path: str, name: str):
    """One function of a file that cannot be imported here (the test platform has its own venv)."""
    import ast
    tree = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    space = {"Path": Path}
    exec(compile(ast.Module([node], []), path, "exec"), space)
    return space[name]


def test_the_rows_are_credentials_for_every_reader_of_app_settings():
    credential_like = _function_of("testplatform/backend/app/api/settings.py", "_credential_like")
    from ba2_trade_platform.core.app_settings import APP_SETTINGS_DEFINITIONS
    from ba2_trade_platform.services._scrub import is_secret_key, mask_setting
    for key in ui_login.UI_LOGIN_KEYS:
        assert key not in APP_SETTINGS_DEFINITIONS, "a declared app setting is shown on the Settings page"
        assert is_secret_key(key), f"the management API would not redact {key}"
        assert mask_setting(key, "value", None) == {"set": True}
        # 'Import keys from the trade app' copies every row this accepts into the test platform's DB and lists its
        # last 4 characters.
        assert not credential_like(key), f"{key} would be copied to the test DB"
        assert key.startswith("ui_login_"), "the stand-alone copy scripts skip the rows by this prefix"


def test_the_settings_page_does_not_even_load_the_rows():
    text = (REPO_ROOT / "ba2_trade_platform" / "ui" / "pages" / "settings.py").read_text(encoding="utf-8")
    loads = re.findall(r"select\(AppSetting\)(?!\.where)", text)
    assert loads == [], "the Settings page reads every AppSetting row, the UI password hash included"


def test_the_settings_export_and_import_skip_the_rows(monkeypatch):
    from tools import settings_export_import as tool
    login = UiLogin(8099)
    login.set_password(pw())
    login.storage_secret()                      # creates the signing key
    before = rows()
    with get_db() as session:
        session.add(AppSetting(key="worker_count", value_str="4"))
        session.commit()
        exported = tool.export_app_settings(session)
        assert [s["key"] for s in exported] == ["worker_count"]
        foreign = [{"key": k, "value_str": "foreign", "value_json": {}, "value_float": None}
                   for k in (*ui_login.UI_LOGIN_KEYS, "worker_count")]
        assert tool.import_app_settings(session, foreign, dry_run=True) == {"created": 0, "updated": 1, "skipped": 2}
        assert tool.import_app_settings(session, foreign, dry_run=False) == {"created": 0, "updated": 1, "skipped": 2}
        session.commit()
    after = rows()
    assert {k: after[k] for k in ui_login.UI_LOGIN_KEYS} == before and after["worker_count"] == "foreign"
    assert login.verify_password(pw())


def test_the_other_tools_that_copy_app_settings_skip_the_rows(tmp_path):
    import json
    trade, test, out = tmp_path / "trade.sqlite", tmp_path / "test.sqlite", tmp_path / "out.json"
    _db_with(trade, [*ui_login.UI_LOGIN_KEYS, "fred_api_key"])
    _db_with(test, [])

    from tools import reset_test_instance
    con = sqlite3.connect(trade)
    try:
        reset_test_instance._export_settings(con, str(out))
    finally:
        con.close()
    assert [r["key"] for r in json.loads(out.read_text(encoding="utf-8"))["rows"]] == ["fred_api_key"]

    seed = _function_of("testplatform/scripts/migrate_cache_layout.py", "_seed_keys_by_value")
    assert seed(trade, test, True)["count"] == 1
    assert _keys(test) == {"fred_api_key"}

    script = (REPO_ROOT / "test_files" / "copy_keys_trade_to_test.py").read_text(encoding="utf-8")
    copies = [line for line in script.splitlines() if "src.appsetting" in line]
    assert copies and all("ui_login_" in line for line in copies)


def test_the_version_footer_does_not_lie_over_the_menu():
    # On a 735px high window the absolutely positioned footer covered "Log out" and took its clicks.
    text = (REPO_ROOT / "ba2_trade_platform" / "ui" / "layout.py").read_text(encoding="utf-8")
    assert "absolute bottom" not in text


# --- ba2-trade --reset-ui-password --------------------------------------------------------------------------------

def _db_with(path: Path, keys) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE appsetting (id INTEGER PRIMARY KEY, key VARCHAR NOT NULL, value_str VARCHAR, "
                "value_json JSON, value_float FLOAT)")
    con.executemany("INSERT INTO appsetting (key, value_str) VALUES (?, ?)", [(k, "v") for k in keys])
    con.commit()
    con.close()


def _keys(path: Path):
    con = sqlite3.connect(path)
    try:
        return {r[0] for r in con.execute("SELECT key FROM appsetting")}
    finally:
        con.close()


def test_the_reset_flag_clears_the_password_and_exits_without_starting(tmp_path):
    db = tmp_path / "db.sqlite"
    _db_with(db, [ui_login.PASSWORD_KEY, ui_login.SIGNING_KEY, "worker_count"])
    run = subprocess.run([sys.executable, str(REPO_ROOT / "main.py"), "--db-file", str(db), "--reset-ui-password"],
                         capture_output=True, text=True, timeout=120, cwd=tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    assert _keys(db) == {ui_login.SIGNING_KEY, "worker_count"}
    assert "setup page" in run.stdout and str(db) in run.stdout
    assert "Wiring" not in run.stdout + run.stderr, "the platform started"
    assert {p.name for p in tmp_path.iterdir()} <= {"db.sqlite", "db.sqlite-wal", "db.sqlite-shm"}


def test_the_reset_flag_refuses_a_missing_db_and_creates_nothing(tmp_path):
    db = tmp_path / "typo.sqlite"
    run = subprocess.run([sys.executable, str(REPO_ROOT / "main.py"), "--db-file", str(db), "--reset-ui-password"],
                         capture_output=True, text=True, timeout=120, cwd=tmp_path)
    assert run.returncode != 0
    assert not db.exists()


def test_a_reset_is_seen_by_the_running_app_without_a_restart(monkeypatch):
    login = UiLogin(8099)
    login.set_password(pw())
    token = login.issue_token()
    assert login.check_token(token) is not None
    with get_db() as session:                   # another process: this object is not told
        session.delete(session.exec(select(AppSetting).where(AppSetting.key == ui_login.PASSWORD_KEY)).first())
        session.commit()
    login._cached_until = 0.0                   # STATE_TTL_SECONDS later
    assert login.has_password() is False and login.check_token(token) is None
    assert ui_login.STATE_TTL_SECONDS <= 5
