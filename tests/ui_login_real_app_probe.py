"""Run by tests/test_ui_login_real_app.py in its OWN process: builds the real UI app exactly as ``main.py`` does
(``import ba2_trade_platform.ui.main``, NiceGUI's own server set-up included) on a throwaway database, but serves it to
a test client instead of a socket, and prints what every registered route answers to a visitor without the cookie.

A separate process because importing ``ui.main`` pulls the whole platform in and changes NiceGUI's global app.
Usage: python tests/ui_login_real_app_probe.py <db file>"""
import json
import re
import sys

db_file = sys.argv[1]

import ba2_trade_platform.config as config  # noqa: E402

config.DB_FILE = db_file
config.HTTP_PORT = 8099

import ba2_common.config as common_config  # noqa: E402
from ba2_common.core.db import configure_db, init_db  # noqa: E402

common_config.DB_FILE = db_file
configure_db(db_file)
import ba2_trade_platform.core.models  # noqa: E402,F401
init_db()

import uvicorn  # noqa: E402

served = {}
uvicorn.Server.run = lambda self, sockets=None: served.update(app=self.config.app, started=setattr(self, "started", True))
import webbrowser  # noqa: E402
webbrowser.open = lambda *a, **k: True

import ba2_trade_platform.ui.main  # noqa: E402,F401
from starlette.routing import Mount  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from ba2_trade_platform.api.auth import require_access, set_allow_remote  # noqa: E402
from ba2_trade_platform.ui import login as login_ui  # noqa: E402

app = served["app"]
login = next(c.cell_contents for c in app.build_middleware_stack.__closure__
             if isinstance(c.cell_contents, login_ui.UiLogin))
code_at_start = login.setup_code
BASE = "http://192.168.1.10:8099"
#: engine.io refuses a handshake without it, which would hide what the login does.
UPGRADE = {"upgrade": "websocket"}


def calls(dependant):
    yield dependant.call
    for child in dependant.dependencies:
        yield from calls(child)


def has_require_access(route) -> bool:
    return hasattr(route, "dependant") and require_access in set(calls(route.dependant))


def flat(routes):
    """The routes, with those of an included router in its place (FastAPI >= 0.137 keeps the router as one object)."""
    for route in routes:
        if hasattr(route, "effective_route_contexts"):
            for context in route.effective_route_contexts():
                yield context.starlette_route or context
        else:
            yield route


def walk(routes, prefix=""):
    """(full path, methods, route) of every route and mount; FastAPI sub-apps are entered."""
    for route in flat(routes):
        if not isinstance(getattr(route, "path", None), str):
            raise TypeError(f"the audit cannot read {route!r}: teach it this kind of route")
        path = prefix + route.path
        inner = getattr(route.app, "routes", None) if isinstance(route, Mount) else None
        if inner:
            yield path + "/", ["GET"], route
            yield from walk(inner, path)
        elif "WebSocket" in type(route).__name__:
            yield path, ["WEBSOCKET"], route
        else:
            yield path, sorted(getattr(route, "methods", None) or ["GET"]), route


def concrete(path):
    return re.sub(r"\{[^}]*\}", "1", path) or "/"


def ask(client, method, path):
    if method == "WEBSOCKET":
        try:
            with client.websocket_connect("ws://192.168.1.10:8099" + path, headers=UPGRADE):
                return {"status": 101}
        except WebSocketDisconnect:
            return {"status": 403}
    answer = client.request(method, path)
    return {"status": answer.status_code, "location": answer.headers.get("location", ""),
            "body": answer.text[:200]}


report = {"routes": [], "extra": {}, "code_at_start": code_at_start}
with TestClient(app, base_url=BASE, client=("192.168.1.66", 50000), follow_redirects=False) as client:
    set_allow_remote(True)              # the API gate at its most open: only the bearer token is left
    for has_password in (False, True):
        if has_password:
            login.set_password("-".join(["fake", "x" * 8]))
        for path, methods, route in walk(app.routes):
            for method in methods:
                target = concrete(path)
                client.cookies.clear()
                report["routes"].append({
                    "path": path, "method": method, "has_password": has_password,
                    "gated": login_ui.has_own_api_gate(target), "require_access": has_require_access(route),
                    "mount": isinstance(route, Mount), "kind": type(route).__name__, **ask(client, method, target)})
        for path in ("/no-such-page", "/docs", "/openapi.json", "/redoc", "/_nicegui_ws/socket.io/?EIO=4&transport=polling"):
            client.cookies.clear()
            report["extra"][f"{path} {has_password}"] = ask(client, "GET", path)
    client.cookies.clear()
    ws_path = "/_nicegui_ws/socket.io/?EIO=4&transport=websocket"
    report["ws_without_cookie"] = ask(client, "WEBSOCKET", ws_path)["status"]
    origin = {"origin": BASE}
    answer = client.post("/login", data={"password": "-".join(["fake", "x" * 8])}, headers=origin)
    report["login"] = {"status": answer.status_code, "cookies": answer.headers.get_list("set-cookie")}
    page = client.get("/tools")
    report["page"] = {"status": page.status_code, "nicegui": "/_nicegui/" in page.text,
                      "cookies": [c.split("=")[0] for c in page.headers.get_list("set-cookie")]}
    with client.websocket_connect("ws://192.168.1.10:8099" + ws_path, headers=UPGRADE) as ws:
        report["ws_with_cookie"] = ws.receive_text()[:1]           # engine.io's "0{...}" open packet
report["public"] = sorted(login_ui.PUBLIC_PATHS)
print("REPORT " + json.dumps(report))
sys.stdout.flush()
import os  # noqa: E402
os._exit(0)
