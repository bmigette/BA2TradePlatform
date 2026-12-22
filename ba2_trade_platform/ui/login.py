"""The web UI's login: the ASGI middleware that enforces it, and its plain HTML pages.

DENY BY DEFAULT. ``LoginMiddleware`` is the outermost layer of the app (``install_login``) and sees every HTTP
request and every WebSocket handshake before anything else does. Without a valid cookie only two things pass:

* ``PUBLIC_PATHS``: the login page, the setup page and the favicon, all three answered HERE. The app behind,
  NiceGUI included, never sees a request without the cookie.
* the management API (``API_PREFIX`` and ``API_PATHS``, HTTP only), which has its own gate: loopback or bearer
  token, see ``api/auth.py``. Any other path under ``/api`` needs the cookie like the rest.

A new page, route or mount is therefore closed until someone edits these lists, and
``tests/test_ui_login_real_app.py`` compares them with the routes of the real app.

The rules (hash, cookie, limiter) are in ``core/ui_login.py``. The pages are server-rendered HTML with inline
CSS and no script.
"""
import asyncio
import time
from html import escape
from pathlib import Path
from typing import Callable, Dict, Optional
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response

from ..api.auth import LOCAL_HOSTNAMES, is_remote_scope
from ..core.ui_login import COOKIE_MAX_AGE, MIN_PASSWORD_LENGTH, AttemptLimiter, Claims, UiLogin, password_problem
from ..logger import logger

LOGIN_PATH = "/login"
SETUP_PATH = "/setup"
LOGOUT_PATH = "/logout"
CHANGE_PATH = "/change-password"
FAVICON_PATH = "/favicon.ico"

#: Reachable without the cookie, and answered by this module.
PUBLIC_PATHS = frozenset({LOGIN_PATH, SETUP_PATH, FAVICON_PATH})
#: Answered by this module too, but only with the cookie.
COOKIE_PATHS = frozenset({LOGOUT_PATH, CHANGE_PATH})

#: Behind ``api.auth.require_access`` (an app-wide dependency of the /api/v1 app) instead of the cookie.
API_PREFIX = "/api/v1"
#: The legacy aliases (``ui/api_routes.py``), behind the same rule. A new one must be added here to be reachable
#: without the cookie.
API_PATHS = frozenset({"/api/reload", "/api/run-schedule", "/api/process-recommendations"})

#: Refused with a bare 401 instead of a redirect to the login page. Shapes the refusal, never the decision.
_NOT_A_PAGE = ("/api", "/static", "/_nicegui", "/_nicegui_ws")
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_MAX_FORM_BYTES = 8192
_FAVICON = Path(__file__).parent / "static" / "favicon.ico"

#: The menu's "Log out" button is a NiceGUI element, so it posts a real form (GET /logout does nothing: a link or
#: an image on another site must not be able to log the operator out).
LOGOUT_JS = (f"const f = document.createElement('form'); f.method = 'POST'; f.action = '{LOGOUT_PATH}'; "
             "document.body.appendChild(f); f.submit();")

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; form-action 'self'; "
                                "base-uri 'none'; frame-ancestors 'none'"),
    # not 'no-referrer': with it browsers send "Origin: null" along with the form
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


def _is_below(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def has_own_api_gate(path: str) -> bool:
    """Whether the management API's own gate, not the cookie, guards this path."""
    return path in API_PATHS or _is_below(path, API_PREFIX)


def safe_next(target: str) -> str:
    """``target`` when it is a path of this app, else ``/``: never another site, never a login page."""
    if not target.startswith("/") or target.startswith("//") or "\\" in target \
            or any(ord(c) <= 32 or ord(c) == 127 for c in target):
        return "/"
    if target.split("?")[0].split("#")[0] in PUBLIC_PATHS | COOKIE_PATHS:
        return "/"
    return target


def is_this_machine(request: Request) -> bool:
    """Whether the request comes from a browser on the PC itself. The API's rule: the peer is loopback AND no proxy
    header is present (uvicorn replaces a loopback peer by what X-Forwarded-For says, and leaves the header) AND
    the page was asked for as localhost, which also catches a tunnel that adds no header and DNS rebinding."""
    if is_remote_scope(request.scope):
        return False
    try:
        return (request.url.hostname or "").lower() in LOCAL_HOSTNAMES
    except ValueError:                                       # an unparseable Host header
        return False


def _same_origin(headers: Headers) -> Optional[bool]:
    """Whether ``Origin`` names the host this request was sent to; None when there is no ``Origin``."""
    origin = headers.get("origin")
    if origin is None:
        return None
    return urlsplit(origin).netloc.lower() == headers.get("host", "").lower() != ""


def install_login(app, port: int, clock: Callable[[], float] = time.time) -> UiLogin:
    """Put the login around ``app`` and return it.

    Not ``app.add_middleware``: the last middleware added is the outermost, and NiceGUI adds its own when the
    server starts. Wrapping the finished stack keeps this one outside whatever is added, and whenever."""
    if app.middleware_stack is not None:
        raise RuntimeError("The login must be installed before the app serves its first request")
    login = UiLogin(port, clock=clock)
    build = app.build_middleware_stack
    app.build_middleware_stack = lambda: LoginMiddleware(build(), login)
    return login


class LoginMiddleware:
    def __init__(self, app, login: UiLogin):
        self.app = app
        self.login = login
        self.limiter = AttemptLimiter()
        #: One password check at a time: parallel guesses cannot outrun the limiter, nor stack up scrypt memory.
        self._password_lock = asyncio.Lock()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
        elif scope["type"] == "http":
            await self._http(scope, receive, _with_page_headers(scope["path"], send))
        elif scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
        # anything else is not served

    # --- the cookie -----------------------------------------------------------------------------------------------

    async def _claims(self, headers: Headers) -> Optional[Claims]:
        tokens = []
        for header in headers.getlist("cookie"):
            for part in header.split(";"):                # not SimpleCookie: it drops everything after a bad part
                name, _, value = part.strip().partition("=")
                if name == self.login.cookie_name:
                    tokens.append(value)
        for token in tokens[:5]:
            claims = await self._check(token)
            if claims is not None:
                return claims
        return None

    async def _check(self, token: str) -> Optional[Claims]:
        if self.login.state_is_cached():
            return self.login.check_token(token)
        return await run_in_threadpool(self.login.check_token, token)

    def _set_cookie(self, response_headers: MutableHeaders, scope, value: str, max_age: int = COOKIE_MAX_AGE) -> None:
        secure = "; Secure" if scope["scheme"] == "https" else ""
        response_headers.append("set-cookie", f"{self.login.cookie_name}={value}; Path=/; Max-Age={max_age}; "
                                              f"HttpOnly; SameSite=Lax{secure}")

    # --- HTTP -----------------------------------------------------------------------------------------------------

    async def _http(self, scope, receive, send):
        path = scope["path"]
        if has_own_api_gate(path):
            await self.app(scope, receive, send)
            return
        if path == FAVICON_PATH:
            await FileResponse(_FAVICON, headers={"Cache-Control": "public, max-age=86400"})(scope, receive, send)
            return
        request = Request(scope, receive)
        try:
            has_password = await run_in_threadpool(self.login.has_password)
            claims = await self._claims(request.headers)
        except Exception as exc:  # noqa: BLE001 -- whatever the DB says, an unknown visitor stays out
            logger.error(f"UI login: could not read the login state, request refused: {exc}", exc_info=True)
            await PlainTextResponse("The login state cannot be read. See the application log.",
                                    status_code=503)(scope, receive, send)
            return
        if path in PUBLIC_PATHS or (claims is not None and path in COOKIE_PATHS):
            try:
                response = await self._own_page(request, has_password, claims)
            except Exception as exc:  # noqa: BLE001 -- the forms hold a password: answer and log it ourselves
                logger.error(f"UI login: {path} failed: {exc}", exc_info=True)
                response = PlainTextResponse("This could not be saved or checked. See the application log.",
                                             status_code=503)
            await response(scope, receive, send)
            return
        if claims is None:
            await self._refusal(request, has_password)(scope, receive, send)
            return
        if request.method not in _SAFE_METHODS and _same_origin(request.headers) is False:
            await PlainTextResponse("Cross-origin request refused", status_code=403)(scope, receive, send)
            return
        if self.login.needs_renewal(claims):
            send = self._renewing(scope, send, claims)
        await self.app(scope, receive, send)

    def _refusal(self, request: Request, has_password: bool) -> Response:
        path = request.scope["path"]
        if request.method not in _SAFE_METHODS or any(_is_below(path, prefix) for prefix in _NOT_A_PAGE):
            return PlainTextResponse("Login required", status_code=401, headers={"Cache-Control": "no-store"})
        target = quote(path, safe="/:@!$&'()*+,;=~-._")
        query = request.scope["query_string"].decode("latin-1")
        target = safe_next(f"{target}?{query}" if query else target)
        page = LOGIN_PATH if has_password else SETUP_PATH
        return _redirect(page if target == "/" else f"{page}?{urlencode({'next': target})}")

    def _renewing(self, scope, send, claims: Claims):
        token = self.login.issue_token(claims.session_id)

        async def renewing_send(message):
            if message["type"] == "http.response.start":
                self._set_cookie(MutableHeaders(scope=message), scope, token)
            await send(message)
        return renewing_send

    # --- WebSocket ------------------------------------------------------------------------------------------------

    async def _websocket(self, scope, receive, send):
        headers = Headers(scope=scope)
        try:
            claims = None if _same_origin(headers) is False else await self._claims(headers)
        except Exception as exc:  # noqa: BLE001 -- as in _http
            logger.error(f"UI login: could not read the login state, WebSocket refused: {exc}", exc_info=True)
            claims = None
        if claims is None:
            await send({"type": "websocket.close", "code": 1008})        # before accept: the client gets HTTP 403
            return
        closed = False

        async def guarded_receive():
            """An open page must not outlive its login: every message (socket.io's own ping reply included, so
            every few seconds) re-checks that the session was not logged out and the password not changed."""
            nonlocal closed
            message = await receive()
            if message["type"] == "websocket.receive" and not closed and not await self._still_valid(headers):
                closed = True
                await send({"type": "websocket.close", "code": 1008})
            return {"type": "websocket.disconnect", "code": 1008} if closed else message

        async def guarded_send(message):
            if not closed:
                await send(message)

        await self.app(scope, guarded_receive, guarded_send)

    async def _still_valid(self, headers: Headers) -> bool:
        try:
            return await self._claims(headers) is not None
        except Exception as exc:  # noqa: BLE001 -- it was logged in: a DB hiccup does not throw the operator out
            logger.error(f"UI login: could not re-check an open page: {exc}", exc_info=True)
            return True

    # --- the pages ------------------------------------------------------------------------------------------------

    async def _own_page(self, request: Request, has_password: bool, claims: Optional[Claims]) -> Response:
        path = request.scope["path"]
        if request.method in _SAFE_METHODS:
            target = safe_next(request.query_params.get("next", "/"))
            if path == LOGOUT_PATH:
                return _redirect("/")
            if path == CHANGE_PATH:
                return self._change_page()
            if claims is not None:
                return _redirect(target)
            wanted = LOGIN_PATH if has_password else SETUP_PATH
            if path != wanted:
                return _redirect(wanted)
            return self._login_page(target) if has_password else self._setup_page(request, target)
        if request.method != "POST":
            return PlainTextResponse("Method not allowed", status_code=405, headers={"Allow": "GET, POST"})
        if _same_origin(request.headers) is not True:
            return PlainTextResponse("This form was not sent from this site.", status_code=403)
        form = await _read_form(request)
        if form is None:
            return PlainTextResponse("Form too large", status_code=413)
        if path == LOGOUT_PATH:
            self.login.revoke(claims)
            response = _redirect(LOGIN_PATH)
            self._set_cookie(response.headers, request.scope, "", max_age=0)
            return response
        async with self._password_lock:
            if path == SETUP_PATH:
                return await self._do_setup(request, form)
            if path == CHANGE_PATH:
                return await self._do_change(request, form)
            return await self._do_login(request, form)

    async def _do_setup(self, request: Request, form: Dict[str, str]) -> Response:
        # the DB, not the cache: a password that exists is never replaced from here
        if (await run_in_threadpool(self.login.state, True)).password_hash is not None:
            return _redirect(LOGIN_PATH)
        target = safe_next(_field(form, "next"))
        if not is_this_machine(request):
            refused = await self._attempt(request, self.login.check_setup_code, _field(form, "setup_code"),
                                          "Wrong setup code.", 403)
            if refused is not None:
                message, status = refused
                return self._setup_page(request, target, message, status)
        problem = _new_password_problem(form)
        if problem is not None:
            return self._setup_page(request, target, problem, 400)
        await run_in_threadpool(self.login.set_password, form["new_password"])
        logger.warning(f"UI login: first password set from {_address(request)}")
        return await self._logged_in(request, _redirect(target))

    async def _do_login(self, request: Request, form: Dict[str, str]) -> Response:
        target = safe_next(_field(form, "next"))
        if (await run_in_threadpool(self.login.state, True)).password_hash is None:
            return _redirect(SETUP_PATH)
        refused = await self._check_password(request, form)
        if refused is not None:
            message, status = refused
            return self._login_page(target, message, status)
        return await self._logged_in(request, _redirect(target))

    async def _do_change(self, request: Request, form: Dict[str, str]) -> Response:
        refused = await self._check_password(request, form)
        if refused is not None:
            message, status = refused
            return self._change_page(message, status)
        problem = _new_password_problem(form)
        if problem is not None:
            return self._change_page(problem, 400)
        await run_in_threadpool(self.login.set_password, form["new_password"])
        return await self._logged_in(request, self._page(
            "Password changed", '<p>The password was changed. Every other browser has to log in again.</p>'
                                '<p><a class="button" href="/settings">Back to the settings</a></p>'))

    async def _check_password(self, request: Request, form: Dict[str, str]):
        return await self._attempt(request, self.login.verify_password, _field(form, "password"),
                                   "Wrong password.", 401)

    async def _attempt(self, request: Request, check: Callable[[str], bool], typed: str, message: str, status: int):
        """One guess at the password or the setup code: None when ``check`` accepts it, else (message, status).
        The caller holds the lock."""
        address = _address(request)
        wait = self.limiter.seconds_blocked(address)
        if wait == 0:
            if await run_in_threadpool(check, typed):
                self.limiter.clear(address)
                return None
            if not self.limiter.record_failure(address):
                return message, status
            wait = self.limiter.seconds_blocked(address)
            logger.warning(f"UI login: too many wrong attempts from {address}, refused for {wait} seconds")
        return f"Too many wrong attempts. Try again in {wait} seconds.", 429

    async def _logged_in(self, request: Request, response: Response) -> Response:
        token = await run_in_threadpool(self.login.issue_token)
        self._set_cookie(response.headers, request.scope, token)
        return response

    def _page(self, title: str, body: str, error: str = "", status: int = 200) -> Response:
        headers = dict(_PAGE_HEADERS)
        if status == 429:
            headers["Retry-After"] = "60"
        alert = f'<p class="error" role="alert">{escape(error)}</p>' if error else ""
        return HTMLResponse(_TEMPLATE.format(title=escape(title), port=self.login.port, alert=alert, body=body),
                            status_code=status, headers=headers)

    def _login_page(self, target: str, error: str = "", status: int = 200) -> Response:
        return self._page("Log in", self._form(LOGIN_PATH, "Log in", _password_input(
            "password", "Password", "current-password", focus=True), target) + _FORGOTTEN, error, status)

    def _setup_page(self, request: Request, target: str, error: str = "", status: int = 200) -> Response:
        intro = ("<p>No password is set on this instance yet. Choose one: every browser will ask for it from now "
                 "on.</p>")
        on_the_pc = is_this_machine(request)
        code = "" if on_the_pc else _setup_code_input(self.login.port)
        return self._page("Choose a password", intro + self._form(
            SETUP_PATH, "Save and log in", code + _new_password_inputs(focus=on_the_pc), target), error, status)

    def _change_page(self, error: str = "", status: int = 200) -> Response:
        fields = _password_input("password", "Current password", "current-password", focus=True)
        return self._page("Change the password", self._form(CHANGE_PATH, "Change password",
                                                            fields + _new_password_inputs())
                          + '<p class="hint"><a href="/settings">Cancel</a></p>', error, status)

    def _form(self, action: str, button: str, fields: str, target: str = "/") -> str:
        # the user name is for password managers only: it tells the instances of one host apart
        return (f'<form method="post" action="{action}">'
                f'<input type="hidden" name="next" value="{escape(target)}">'
                f'<input class="manager" type="text" name="username" value="ba2-{self.login.port}" '
                f'autocomplete="username" readonly tabindex="-1" aria-hidden="true">'
                f'{fields}<button type="submit">{escape(button)}</button></form>')


def _with_page_headers(path: str, send):
    """No HTML of this app may be framed (it embeds none of its own pages), and no page behind the login may stay
    in a browser cache. The assets keep their own caching; the API's only HTML is its docs page."""
    storable = has_own_api_gate(path) or any(_is_below(path, prefix) for prefix in _NOT_A_PAGE)

    async def send_with_headers(message):
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            if headers.get("content-type", "").lower().startswith("text/html"):
                headers["X-Frame-Options"] = "DENY"
                if not storable:
                    headers["Cache-Control"] = "no-store"
        await send(message)
    return send_with_headers


def _redirect(target: str) -> Response:
    return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})


def _address(request: Request) -> str:
    return "unknown" if request.client is None else request.client.host


def _field(form: Dict[str, str], name: str) -> str:
    return form[name] if name in form else ""


def _new_password_problem(form: Dict[str, str]) -> Optional[str]:
    if _field(form, "new_password") != _field(form, "repeat_password"):
        return "The two passwords do not match."
    return password_problem(_field(form, "new_password"))


async def _read_form(request: Request) -> Optional[Dict[str, str]]:
    """The urlencoded fields, or None when the body is larger than any of these forms can be."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_FORM_BYTES:
            return None
    return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))


def _password_input(name: str, label: str, autocomplete: str, focus: bool = False) -> str:
    rule = f' minlength="{MIN_PASSWORD_LENGTH}"' if autocomplete == "new-password" else ""
    return (f'<label for="{name}">{label}</label><input id="{name}" name="{name}" type="password" '
            f'autocomplete="{autocomplete}" required{rule}{" autofocus" if focus else ""}>')


def _setup_code_input(port: int) -> str:
    return ('<label for="setup_code">Setup code (8 digits)</label>'
            '<input id="setup_code" name="setup_code" type="text" inputmode="numeric" autocomplete="one-time-code" '
            'required autofocus>'
            f'<p class="hint near">It is shown in the app&#x27;s window on the PC, and in its log. '
            f'Opening http://localhost:{port} on the PC itself needs no code.</p>')


def _new_password_inputs(focus: bool = False) -> str:
    return (_password_input("new_password", f"New password (at least {MIN_PASSWORD_LENGTH} characters)",
                            "new-password", focus)
            + _password_input("repeat_password", "New password again", "new-password"))


_FORGOTTEN = ('<p class="hint">Forgotten? On the machine that runs the platform:<br>'
              "<code>ba2-trade --db-file &lt;this instance's database&gt; --reset-ui-password</code><br>"
              "then reload this page to choose a new one.</p>")

_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{title} - BA2 Trade Platform</title>
<style>
* {{ box-sizing: border-box; }}
body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 16px;
       background: #1a1f2e; color: #e8eaed; font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ width: 100%; max-width: 400px; padding: 28px 24px; background: #252b3b; border: 1px solid #3a4256;
       border-radius: 12px; }}
h1 {{ margin: 0; font-size: 22px; }}
.instance {{ margin: 0 0 20px; color: #a0aec0; font-size: 14px; }}
label {{ display: block; margin: 16px 0 6px; }}
input {{ width: 100%; padding: 12px; font-size: 16px; color: #e8eaed; background: #1a1f2e;
        border: 1px solid #5b6680; border-radius: 8px; }}
input:focus, button:focus-visible, a:focus-visible {{ outline: 2px solid #00d4aa; outline-offset: 1px; }}
.manager {{ position: absolute; width: 1px; height: 1px; padding: 0; border: 0; opacity: 0; pointer-events: none; }}
button, .button {{ display: block; width: 100%; margin-top: 24px; padding: 12px; font-size: 16px; font-weight: 600;
        text-align: center; text-decoration: none; color: #10231f; background: #00d4aa; border: 0;
        border-radius: 8px; cursor: pointer; }}
a {{ color: #00d4aa; }}
a.button {{ color: #10231f; }}
.error {{ margin: 0; padding: 10px 12px; color: #ffd9d9; background: #5a2430; border-radius: 8px; }}
.hint {{ margin: 24px 0 0; color: #a0aec0; font-size: 14px; }}
.near {{ margin-top: 6px; }}
code {{ overflow-wrap: anywhere; color: #e8eaed; }}
</style>
</head>
<body>
<main>
<h1>{title}</h1>
<p class="instance">BA2 Trade Platform, port {port}</p>
{alert}
{body}
</main>
</body>
</html>
"""
