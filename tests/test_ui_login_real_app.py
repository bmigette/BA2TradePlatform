"""Every route of the REAL app is public by the explicit list, behind the API gate, or refused without the cookie.

A new page or endpoint is refused by default, so this fails when somebody OPENS one: by adding it to a list of
``ui/login.py`` (update the lists here only after deciding that it may be public), or by adding a route below
/api/v1 that does not carry ``require_access``."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ba2_trade_platform.ui import login as login_ui

REPO_ROOT = Path(__file__).resolve().parents[1]
PROBE = Path(__file__).with_name("ui_login_real_app_probe.py")

EXPECTED_PUBLIC = {"/login", "/setup", "/favicon.ico"}
EXPECTED_API_ALIASES = {"/api/reload", "/api/run-schedule", "/api/process-recommendations"}


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    folder = tmp_path_factory.mktemp("ui-login-real-app")
    env = {**os.environ, "DB_FILE": str(folder / "db.sqlite"), "LOG_FOLDER": str(folder / "logs"),
           "CACHE_FOLDER": str(folder / "cache"), "NICEGUI_STORAGE_PATH": str(folder / "nicegui"), "PYTHONIOENCODING": "utf-8",
           "PYTHONPATH": os.pathsep.join(str(p) for p in (
               REPO_ROOT, *(REPO_ROOT / "packages" / n for n in ("common", "providers", "experts"))))}
    env.pop("PYTEST_CURRENT_TEST", None)                 # NiceGUI behaves differently under pytest
    run = subprocess.run([sys.executable, str(PROBE), str(folder / "db.sqlite")], cwd=folder, env=env,
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    lines = [line for line in run.stdout.splitlines() if line.startswith("REPORT ")]
    assert lines, f"the probe printed no report\n{run.stdout[-2000:]}\n{run.stderr[-4000:]}"
    return {**json.loads(lines[-1][len("REPORT "):]), "console": run.stdout}


def verdict(route) -> str:
    """'public', 'api' or 'refused'; anything else is an open route."""
    if route["path"] in EXPECTED_PUBLIC:
        return "public"
    if route["gated"]:
        # the probe calls from another machine with remote access ON and no token
        if route["require_access"] and route["status"] in (401, 403):
            return "api"
        if route["mount"] and route["status"] in (401, 403, 404):       # the sub-app itself, not one of its routes
            return "api"
        return "OPEN"
    if route["status"] in (401, 403) or (route["status"] == 303 and
                                         route["location"].split("?")[0] in ("/login", "/setup")):
        return "refused"
    return "OPEN"


def test_the_public_lists_are_exactly_these():
    assert login_ui.PUBLIC_PATHS == EXPECTED_PUBLIC
    assert login_ui.API_PATHS == EXPECTED_API_ALIASES
    assert login_ui.API_PREFIX == "/api/v1"


def test_every_registered_route_is_closed_without_the_cookie(report):
    routes = report["routes"]
    paths = {r["path"] for r in routes}
    # the walk really saw the app: pages, assets, socket.io, the API and its aliases
    assert {"/", "/settings", "/livetrades", "/api/reload", "/api/v1/ping", "/api/v1/docs", "/favicon.ico"} <= paths
    assert any(p.startswith("/_nicegui_ws") for p in paths) and any("/libraries/" in p for p in paths)
    assert len(paths) > 60
    open_routes = [(r["method"], r["path"], r["status"], r["has_password"]) for r in routes if verdict(r) == "OPEN"]
    assert open_routes == []


def test_every_api_alias_is_registered_and_gated(report):
    gated = {r["path"] for r in report["routes"] if r["require_access"] and not r["path"].startswith("/api/v1")}
    assert gated == EXPECTED_API_ALIASES, "ui/login.py API_PATHS and ui/api_routes.py disagree"


@pytest.mark.parametrize("route", [
    {"path": "/api/v1/new", "gated": True, "require_access": False, "mount": False, "status": 200, "location": ""},
    {"path": "/api/v1/new", "gated": True, "require_access": False, "mount": False, "status": 422, "location": ""},
    {"path": "/new-page", "gated": False, "require_access": False, "mount": False, "status": 200, "location": ""},
    {"path": "/new-page", "gated": False, "require_access": False, "mount": False, "status": 303, "location": "/x"},
])
def test_the_audit_recognises_an_open_route(route):
    assert verdict(route) == "OPEN"


def test_unknown_paths_and_the_docs_do_not_open_either(report):
    for name, answer in report["extra"].items():
        assert answer["status"] in (303, 401), (name, answer)


def test_with_the_cookie_a_page_and_its_websocket_open(report):
    assert report["ws_without_cookie"] == 403
    assert report["login"]["status"] == 303 and report["login"]["cookies"][0].startswith("ba2_login_8099=")
    assert report["page"]["status"] == 200 and report["page"]["nicegui"]
    assert report["ws_with_cookie"] == "0"


def test_the_setup_code_is_on_the_console_at_start(report):
    code = report["code_at_start"]
    assert code and len(code) == 8
    before_ready = report["console"].split("NiceGUI ready")[0]
    assert f"type the setup code {code}" in before_ready and "http://localhost:8099" in before_ready


def test_the_session_cookie_of_nicegui_carries_the_port(report):
    # Each instance now signs with its own secret: under one shared name the instances of a host would keep
    # throwing away each other's session (account filter, remembered tabs).
    assert report["page"]["cookies"] == ["ba2_session_8099"]
