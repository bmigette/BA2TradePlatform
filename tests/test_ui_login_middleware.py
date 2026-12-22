"""The login middleware (ui/login.py) over a small app: what opens without the cookie, what does not.

The real app's routes are enumerated in tests/test_ui_login_real_app.py."""
import re

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from ba2_trade_platform.api.app import register_management_api
from ba2_trade_platform.core import ui_login
from ba2_trade_platform.ui import login as login_ui
from tests.api_helpers import auth_headers, set_api_token

pytestmark = pytest.mark.api_db
PORT = 8099
BASE = f"http://localhost:{PORT}"
#: Absolute: a bare path goes to the host 'testserver', for which the client holds no cookie.
WS_PATH = f"ws://localhost:{PORT}/_nicegui_ws/socket.io/?EIO=4&transport=websocket"
HTML = {"accept": "text/html"}


def pw(tag: str = "a") -> str:
    return "-".join(["fake", tag, "x" * 6])


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def warnings_logged(monkeypatch):
    lines = []
    monkeypatch.setattr(login_ui.logger, "warning", lambda msg, *a, **k: lines.append(str(msg)))
    return lines


@pytest.fixture
def console(monkeypatch):
    lines = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: lines.append(" ".join(str(x) for x in a)))
    return lines


def make_app(port=PORT, clock=None):
    app = FastAPI()
    register_management_api(app)
    app.state.hits = []

    @app.get("/")
    @app.get("/settings")
    @app.get("/market_analysis/{n}")
    @app.get("/static/styles.css")
    @app.get("/api/rogue")
    @app.post("/upload")
    def page():
        app.state.hits.append("page")
        return PlainTextResponse("PROTECTED")

    @app.get("/html")
    @app.get("/static/page.html")
    def html():
        from fastapi.responses import HTMLResponse
        return HTMLResponse("<p>x</p>", headers={"cache-control": "public, max-age=60"})

    @app.websocket("/_nicegui_ws/socket.io/")
    async def socket(ws: WebSocket):
        app.state.hits.append("ws")
        await ws.accept()
        try:
            while True:
                await ws.send_text("echo " + await ws.receive_text())
        except WebSocketDisconnect:
            app.state.hits.append("ws closed")

    kwargs = {} if clock is None else {"clock": clock}
    app.state.login = login_ui.install_login(app, port, **kwargs)
    # Added AFTER the login, as NiceGUI does at server start: it must still end up inside the login.
    from starlette.middleware.sessions import SessionMiddleware
    app.add_middleware(SessionMiddleware, secret_key="x" * 8, session_cookie="inner")
    return app


def browser(app, host="192.168.1.20", base=BASE, **kwargs):
    return TestClient(app, base_url=base, client=(host, 50000), follow_redirects=False, **kwargs)


def post(client, path, data, origin=BASE, **kwargs):
    headers = {} if origin is None else {"origin": origin}
    return client.post(path, data=data, headers=headers, **kwargs)


def setup(client, password=None, code=None, **kwargs):
    password = password or pw()
    data = {"new_password": password, "repeat_password": password}
    if code is not None:
        data["setup_code"] = code
    return post(client, "/setup", data, **kwargs)


def on_the_pc(app, **kwargs):
    return browser(app, host="127.0.0.1", **kwargs)


def another(code: str) -> str:
    return "".join(str((int(digit) + 1) % 10) for digit in code)


def sign_in(client, password=None, **kwargs):
    return post(client, "/login", {"password": password or pw(), **kwargs})


def forget_password(app):
    """What ``--reset-ui-password`` does from another process, once the running app has noticed."""
    from sqlmodel import delete
    from ba2_trade_platform.core.db import get_db
    from ba2_trade_platform.core.models import AppSetting
    with get_db() as session:
        session.exec(delete(AppSetting).where(AppSetting.key == ui_login.PASSWORD_KEY))
        session.commit()
    app.state.login._cached_until = 0.0


def cookie_of(client, port=PORT):
    return client.cookies.get(f"ba2_login_{port}")


@pytest.fixture
def app():
    return make_app()


@pytest.fixture
def ready(app):
    app.state.login.set_password(pw())
    return app


# --- 1. first visit -----------------------------------------------------------------------------------------------

def test_before_setup_every_page_leads_to_the_setup_page_and_nothing_else_opens(app):
    client = browser(app)
    for path in ("/", "/settings", "/login", "/change-password"):
        answer = client.get(path)
        assert answer.status_code == 303 and answer.headers["location"].split("?")[0] == "/setup", path
    assert client.get("/static/styles.css").status_code == 401
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(WS_PATH):
            pass
    assert app.state.hits == []


def test_the_setup_stores_the_password_logs_in_and_cannot_be_repeated(app):
    client = on_the_pc(app)
    page = client.get("/setup")
    assert page.status_code == 200 and page.text.count('autocomplete="new-password"') == 2
    answer = setup(client)
    assert answer.status_code == 303 and answer.headers["location"] == "/"
    assert client.get("/").text == "PROTECTED"

    intruder = browser(app, host="192.168.1.66")
    assert intruder.get("/setup").headers["location"] == "/login"
    assert setup(intruder, pw("b")).headers["location"] == "/login"
    assert app.state.login.verify_password(pw()) and not app.state.login.verify_password(pw("b"))
    assert cookie_of(intruder) is None


@pytest.mark.parametrize("new,repeat,message", [("short", "short", "at least 8"), (pw(), pw("b"), "do not match")])
def test_the_setup_refuses_a_short_or_mistyped_password(app, new, repeat, message):
    client = on_the_pc(app)
    answer = post(client, "/setup", {"new_password": new, "repeat_password": repeat})
    assert answer.status_code == 400 and message in answer.text
    assert new not in answer.text
    assert not app.state.login.has_password()


# --- the setup code: who may choose the first password ---------------------------------------------------------------

def test_a_remote_visitor_needs_the_setup_code(app, console, warnings_logged):
    remote = browser(app)
    page = remote.get("/setup")
    code = app.state.login.setup_code
    assert re.fullmatch(r"[0-9]{8}", code)
    assert code not in page.text
    assert 'name="setup_code"' in page.text and "shown in the app&#x27;s window on the PC" in page.text
    assert f"http://localhost:{PORT}" in page.text and "needs no code" in page.text
    assert setup(remote).status_code == 403
    assert setup(remote, code="").status_code == 403
    assert setup(remote, code=another(code)).status_code == 403
    assert setup(remote, code="\u0661" * 8).status_code == 403
    assert not app.state.login.has_password()
    assert setup(remote, code=f" {code[:4]} {code[4:]} ").status_code == 303, "typed with blanks"
    assert app.state.login.verify_password(pw()) and remote.get("/").text == "PROTECTED"
    assert app.state.login.setup_code is None


def test_the_code_is_announced_once_on_the_console_and_in_the_log(app, console, warnings_logged):
    remote = browser(app)
    for _ in range(3):
        remote.get("/setup")
    code = app.state.login.setup_code
    assert len([line for line in console if code in line]) == 1
    assert len([line for line in warnings_logged if code in line]) == 1
    assert "first password" in [line for line in warnings_logged if code in line][0]


def test_the_pc_itself_needs_no_code(app):
    pc = on_the_pc(app)
    assert "setup_code" not in pc.get("/setup").text
    assert setup(pc).status_code == 303
    assert app.state.login.verify_password(pw())


@pytest.mark.parametrize("header", ["x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host"])
def test_a_request_relayed_by_a_local_proxy_is_not_the_pc(app, header):
    relayed = on_the_pc(app, headers={header: "127.0.0.1"})
    assert "setup_code" in relayed.get("/setup").text
    assert setup(relayed).status_code == 403
    assert not app.state.login.has_password()


def test_a_loopback_request_for_another_host_name_is_not_the_pc(app):
    # A tunnel that adds no header, or a web page whose name was re-pointed at 127.0.0.1 (DNS rebinding)
    other = on_the_pc(app, base=f"http://evil.example:{PORT}")
    assert "setup_code" in other.get("/setup").text
    assert setup(other, origin=f"http://evil.example:{PORT}").status_code == 403
    assert not app.state.login.has_password()


def test_uvicorns_proxy_headers_do_not_turn_a_lan_client_into_the_pc(app):
    """The server wraps the app in uvicorn's ProxyHeadersMiddleware, which rewrites the peer of a request that
    comes from loopback to what X-Forwarded-For says."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    served = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    for peer in ("127.0.0.1", "192.168.1.20"):
        client = TestClient(served, base_url=BASE, client=(peer, 50000), follow_redirects=False,
                            headers={"x-forwarded-for": "127.0.0.1"})
        assert setup(client).status_code == 403, peer
    assert not app.state.login.has_password()


def test_guessing_the_code_is_limited_like_the_password(app, warnings_logged):
    guesser = browser(app, host="192.168.1.66")
    guesser.get("/setup")
    code = app.state.login.setup_code
    codes = [setup(guesser, code=another(code)).status_code for _ in range(6)]
    assert codes == [403, 403, 403, 403, 429, 429]
    assert setup(guesser, code=code).status_code == 429, "the right code during the pause"
    assert len([line for line in warnings_logged if "192.168.1.66" in line]) == 1
    assert setup(on_the_pc(app)).status_code == 303, "the PC itself is not held up"


def test_a_reset_while_running_makes_a_new_code(ready):
    assert ready.state.login.setup_code is None
    forget_password(ready)
    remote = browser(ready)
    remote.get("/setup")
    first = ready.state.login.setup_code
    assert first and setup(remote).status_code == 403
    assert setup(remote, code=first).status_code == 303
    forget_password(ready)
    browser(ready).get("/setup")
    assert ready.state.login.setup_code not in (None, first)


def test_an_old_code_is_dropped_when_the_password_appears_from_elsewhere(app):
    browser(app).get("/setup")
    assert app.state.login.setup_code
    from ba2_trade_platform.core.ui_login import UiLogin
    UiLogin(8098).set_password(pw())             # another instance on the same DB
    app.state.login._cached_until = 0.0
    assert browser(app).get("/").headers["location"].startswith("/login")
    assert app.state.login.setup_code is None


# --- 2. login and return --------------------------------------------------------------------------------------------

def test_a_page_without_cookie_redirects_to_login_and_back(ready):
    client = browser(ready)
    answer = client.get("/market_analysis/7?tab=a%20b&x=1", headers=HTML)
    assert answer.status_code == 303
    form = client.get(answer.headers["location"])
    assert form.status_code == 200
    target = re.search(r'name="next" value="([^"]*)"', form.text).group(1).replace("&amp;", "&")
    answer = sign_in(client, next=target)
    assert answer.status_code == 303 and answer.headers["location"] == "/market_analysis/7?tab=a%20b&x=1"
    assert client.get(answer.headers["location"]).text == "PROTECTED"


@pytest.mark.parametrize("target", [
    "https://evil.example/", "//evil.example/", "/\\evil.example", "\\\\evil.example", "javascript:alert(1)", "",
    "/\t/evil.example", "/\n/evil.example", " //evil.example", "evil", "/login", "/logout", "/setup?next=/setup"])
def test_no_open_redirect(ready, target):
    answer = sign_in(browser(ready), next=target)
    assert answer.status_code == 303 and answer.headers["location"] == "/"


def test_the_next_value_is_escaped_in_the_page(ready):
    page = browser(ready).get("/login", params={"next": '/x"><script>alert(1)</script>'})
    assert "<script" not in page.text


def test_assets_and_sockets_get_a_plain_refusal_not_a_login_page(ready):
    client = browser(ready)
    for path in ("/static/styles.css", "/_nicegui/x/static/a.js",
                 "/_nicegui_ws/socket.io/?EIO=4&transport=polling", "/api/rogue"):
        assert client.get(path).status_code == 401, path
    assert client.post("/upload").status_code == 401
    assert ready.state.hits == []


def test_a_wrong_password_is_refused_without_a_cookie(ready):
    client = browser(ready)
    answer = sign_in(client, pw("b"))
    assert answer.status_code == 401 and "set-cookie" not in answer.headers
    assert pw("b") not in answer.text


# --- 4. cookie ------------------------------------------------------------------------------------------------------

def test_cookie_attributes(ready):
    header = sign_in(browser(ready)).headers["set-cookie"]
    name, _, rest = header.partition("=")
    assert name == f"ba2_login_{PORT}"
    attributes = {part.strip().lower() for part in rest.split(";")[1:]}
    assert {"httponly", "samesite=lax", "path=/", f"max-age={90 * 86400}"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)


def test_the_cookie_is_renewed_while_in_use_and_not_on_every_request():
    clock = Clock()
    app = make_app(clock=clock)
    app.state.login.set_password(pw())
    client = browser(app)
    sign_in(client)
    first = cookie_of(client)
    assert "ba2_login" not in client.get("/").headers.get("set-cookie", "")
    clock.now += 2 * 86400
    assert "ba2_login" in client.get("/").headers["set-cookie"]
    assert cookie_of(client) != first
    clock.now += 89 * 86400                       # 91 days after the login, 89 after the renewal
    assert client.get("/").text == "PROTECTED"
    stale = browser(app, cookies={f"ba2_login_{PORT}": first})
    assert stale.get("/").status_code == 303


def test_tampered_expired_and_foreign_cookies_open_nothing(ready):
    client = browser(ready)
    sign_in(client)
    good = cookie_of(client)
    other_port = make_app(port=8098)              # same DB, so same password and signing key
    neighbour = browser(other_port, base="http://localhost:8098")
    post(neighbour, "/login", {"password": pw()}, origin="http://localhost:8098")
    foreign = cookie_of(neighbour, 8098)
    assert foreign
    for value in (good[:-1] + ("0" if good[-1] != "0" else "1"), foreign, "x", ""):
        bad = browser(ready, cookies={f"ba2_login_{PORT}": value})
        assert bad.get("/").status_code == 303, value
        with pytest.raises(WebSocketDisconnect):
            with bad.websocket_connect(WS_PATH):
                pass
    assert browser(ready, cookies={"ba2_login_8098": foreign}).get("/").status_code == 303
    assert ready.state.hits == []


def test_junk_cookies_of_other_apps_do_not_hide_the_login(ready):
    client = browser(ready)
    sign_in(client)
    raw = f'a={{"x": 1}}; b; =c; ba2_login_{PORT}=junk; ba2_login_{PORT}={cookie_of(client)}; z="'
    assert browser(ready).get("/", headers={"cookie": raw}).text == "PROTECTED"


# --- WebSocket --------------------------------------------------------------------------------------------------------

def test_the_websocket_needs_the_cookie(ready):
    client = browser(ready)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(WS_PATH):
            pass
    assert ready.state.hits == [], "the handshake reached the app"
    sign_in(client)
    with client.websocket_connect(WS_PATH) as ws:
        ws.send_text("1")
        assert ws.receive_text() == "echo 1"


def test_a_websocket_from_another_origin_is_refused_even_with_the_cookie(ready):
    client = browser(ready)
    sign_in(client)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(WS_PATH, headers={"origin": "http://localhost:9999"}):
            pass
    with client.websocket_connect(WS_PATH, headers={"origin": BASE}) as ws:
        ws.send_text("1")
        assert ws.receive_text() == "echo 1"


def test_no_websocket_goes_through_on_an_api_path(ready):
    with pytest.raises(WebSocketDisconnect) as refused:
        with browser(ready, host="127.0.0.1").websocket_connect(f"ws://localhost:{PORT}/api/v1/ping"):
            pass
    assert refused.value.code == 1008


@pytest.mark.parametrize("ending", ["password", "logout"])
def test_an_open_websocket_dies_on_password_change_and_logout(ready, ending):
    client = browser(ready)
    sign_in(client)
    with client.websocket_connect(WS_PATH) as ws:
        ws.send_text("1")
        assert ws.receive_text() == "echo 1"
        if ending == "password":
            ready.state.login.set_password(pw("b"))
        else:
            assert post(client, "/logout", {}).status_code == 303
        ws.send_text("2")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_text()
        assert closed.value.code == 1008
    assert ready.state.hits[-1] == "ws closed"


# --- 5. change password, log out --------------------------------------------------------------------------------------

def test_change_password_asks_the_current_one_and_logs_the_others_out(ready):
    mine, other = browser(ready), browser(ready, host="192.168.1.21")
    sign_in(mine)
    sign_in(other)
    new = {"new_password": pw("b"), "repeat_password": pw("b")}
    page = mine.get("/change-password")
    assert 'autocomplete="current-password"' in page.text and page.text.count('autocomplete="new-password"') == 2
    assert post(mine, "/change-password", {"password": pw("c"), **new}).status_code == 401
    assert ready.state.login.verify_password(pw())
    answer = post(mine, "/change-password", {"password": pw(), **new})
    assert answer.status_code == 200 and "changed" in answer.text
    assert mine.get("/").text == "PROTECTED", "the browser that changed it stays logged in"
    assert other.get("/").status_code == 303
    assert sign_in(other).status_code == 401 and sign_in(other, pw("b")).status_code == 303


def test_change_password_needs_the_cookie(ready):
    client = browser(ready)
    assert client.get("/change-password").status_code == 303
    answer = post(client, "/change-password",
                  {"password": pw(), "new_password": pw("b"), "repeat_password": pw("b")})
    assert answer.status_code in (303, 401)
    assert ready.state.login.verify_password(pw())


def test_logout_drops_the_cookie_and_the_session(ready):
    client = browser(ready)
    sign_in(client)
    copy = cookie_of(client)
    assert client.get("/logout").headers["location"] == "/", "a link or an image must not log out"
    assert client.get("/").text == "PROTECTED"
    answer = post(client, "/logout", {})
    assert answer.status_code == 303 and answer.headers["location"] == "/login"
    assert not cookie_of(client)
    assert client.get("/").status_code == 303
    assert browser(ready, cookies={f"ba2_login_{PORT}": copy}).get("/").status_code == 303


# --- 6. reset ---------------------------------------------------------------------------------------------------------

def test_after_a_reset_the_next_visit_is_the_setup_page(ready):
    client = browser(ready)
    sign_in(client)
    forget_password(ready)
    assert client.get("/").headers["location"].startswith("/setup")


def test_the_login_page_tells_how_to_reset(ready):
    assert "--reset-ui-password" in browser(ready).get("/login").text


# --- 7. brute force -----------------------------------------------------------------------------------------------------

def test_five_wrong_passwords_block_that_address_only(ready, warnings_logged):
    guesser = browser(ready, host="192.168.1.66")
    codes = [sign_in(guesser, pw("b")).status_code for _ in range(6)]
    assert codes == [401, 401, 401, 401, 429, 429]
    blocked = sign_in(guesser)
    assert blocked.status_code == 429 and 0 < int(blocked.headers["retry-after"]) <= 60
    assert cookie_of(guesser) is None, "the right password during the pause must not open either"
    assert sign_in(browser(ready)).status_code == 303
    assert len(warnings_logged) == 1 and "192.168.1.66" in warnings_logged[0]
    assert pw("b") not in warnings_logged[0]


def test_the_change_password_form_is_no_way_around_the_limit(ready):
    client = browser(ready)
    sign_in(client)
    data = {"password": pw("z"), "new_password": pw("b"), "repeat_password": pw("b")}
    assert [post(client, "/change-password", data).status_code for _ in range(6)][-1] == 429
    assert sign_in(browser(ready)).status_code == 429


# --- cross-site posting -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("origin", ["http://evil.example", "http://localhost:9999", "null", None])
def test_forms_posted_from_elsewhere_are_refused(ready, origin):
    client = browser(ready)
    assert post(client, "/login", {"password": pw()}, origin=origin).status_code == 403
    sign_in(client)
    assert post(client, "/logout", {}, origin=origin).status_code == 403
    assert client.get("/").text == "PROTECTED"
    data = {"password": pw(), "new_password": pw("b"), "repeat_password": pw("b")}
    assert post(client, "/change-password", data, origin=origin).status_code == 403
    assert ready.state.login.verify_password(pw())


def test_a_cross_origin_write_to_a_protected_path_is_refused(ready):
    client = browser(ready)
    sign_in(client)
    assert client.post("/upload", headers={"origin": "http://localhost:9999"}).status_code == 403
    assert client.post("/upload", headers={"origin": BASE}).text == "PROTECTED"


def test_an_oversized_form_is_refused(ready):
    assert sign_in(browser(ready), "x" * 100_000).status_code == 413


# --- the pages ------------------------------------------------------------------------------------------------------------

def test_the_pages_are_self_contained(ready):
    page = browser(ready).get("/login")
    assert "<script" not in page.text and "nicegui" not in page.text.lower() and "<link" not in page.text
    assert 'autocomplete="current-password"' in page.text and 'name="viewport"' in page.text
    assert re.search(r"input\s*\{[^}]*font-size:\s*16px", page.text), "iOS zooms on smaller inputs"
    assert page.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert str(PORT) in page.text, "three instances, one page: say which one this is"
    # 'no-referrer' would make browsers send 'Origin: null' with the form
    assert page.headers["referrer-policy"] == "same-origin"


def test_favicon_is_public_and_touches_nothing_else(ready):
    answer = browser(ready).get("/favicon.ico")
    assert answer.status_code == 200 and answer.headers["content-type"].startswith("image/")
    assert "set-cookie" not in answer.headers


def test_html_is_never_framed_and_protected_pages_are_never_stored(ready):
    client = browser(ready)
    assert client.get("/login").headers["x-frame-options"] == "DENY"
    sign_in(client)
    page = client.get("/html")
    assert page.headers.get_list("x-frame-options") == ["DENY"]
    assert page.headers.get_list("cache-control") == ["no-store"]
    asset = client.get("/static/page.html")
    assert asset.headers["cache-control"] == "public, max-age=60" and asset.headers["x-frame-options"] == "DENY"
    assert "x-frame-options" not in client.get("/").headers, "plain text"
    docs = on_the_pc(ready, base="http://localhost").get("/api/v1/docs")
    assert docs.status_code == 200 and docs.headers["x-frame-options"] == "DENY"


def test_a_failed_save_answers_cleanly(app, monkeypatch):
    def broken(key, value):
        raise ui_login.LoginStoreError("disk full")
    monkeypatch.setattr(ui_login, "_write_row", broken)
    app.state.login._state = ui_login._State(None, "k" * 43)
    app.state.login._cached_until = float("inf")
    monkeypatch.setattr(app.state.login, "state", lambda fresh=False: app.state.login._state)
    answer = setup(on_the_pc(app))
    assert answer.status_code == 503 and "set-cookie" not in answer.headers


# --- the API keeps its own gate --------------------------------------------------------------------------------------------

def test_the_api_works_as_before_without_a_cookie(ready):
    set_api_token()
    local = browser(ready, host="127.0.0.1", base="http://localhost")
    assert local.get("/api/v1/ping").status_code == 200
    assert local.post("/api/reload", json={}).status_code == 401, "a write needs the bearer token"
    assert local.post("/api/reload", json={}, headers=auth_headers()).status_code == 200
    remote = browser(ready)
    for path in ("/api/v1/ping", "/api/v1/docs", "/api/v1/none"):
        answer = remote.get(path)
        assert answer.status_code == 403 and answer.json()["error"] == "remote_disabled", path


def test_the_api_works_before_a_password_is_set(app):
    assert browser(app, host="127.0.0.1", base="http://localhost").get("/api/v1/ping").status_code == 200


def test_the_login_cookie_does_not_open_the_api(ready):
    client = browser(ready)
    sign_in(client)
    assert client.get("/api/v1/ping").status_code == 403


@pytest.mark.parametrize("path", ["/api/rogue", "/api", "/api/", "/api/nothing", "/api/v10", "/api/v1x/ping",
                                  "/api/reload/x", "/apix", "/API/v1/ping", "//api/v1/ping"])
def test_paths_the_api_gate_does_not_cover_need_the_cookie(ready, path):
    local = browser(ready, host="127.0.0.1", base="http://localhost")
    answer = local.request("GET", "http://localhost" + path)
    assert answer.status_code in (303, 401) and "PROTECTED" not in answer.text
    assert ready.state.hits == []


# --- failure --------------------------------------------------------------------------------------------------------------

def test_an_unreadable_db_closes_the_ui(ready, monkeypatch):
    client = browser(ready)
    sign_in(client)

    def broken():
        raise RuntimeError("database is gone")
    monkeypatch.setattr(ui_login, "_read_rows", broken)
    ready.state.login._cached_until = 0.0
    assert client.get("/").status_code == 503
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(WS_PATH):
            pass


def test_the_login_refuses_to_be_installed_too_late():
    app = FastAPI()
    with TestClient(app) as client:
        client.get("/")
        with pytest.raises(RuntimeError):
            login_ui.install_login(app, PORT)
