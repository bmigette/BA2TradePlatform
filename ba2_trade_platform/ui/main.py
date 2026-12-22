from nicegui import ui, Client, app
from .pages import overview, settings, marketanalysis, market_analysis_detail, rulesettest, marketanalysishistory, smart_risk_manager_detail, activity_monitor, live_trades, tools, portfolio_allocation, style_view
from .layout import layout_render
from ..api.app import register_management_api
from pathlib import Path
from ..logger import logger

# Management HTTP API (non-UI): /api/v1 sub-app + the legacy /api/* aliases. `app` here is the FastAPI
# instance NiceGUI wraps, same object `app.on_shutdown` below hooks into.
register_management_api(app)

# Configure NiceGUI JavaScript timeout globally
# This affects all JavaScript requests throughout the application
try:
    # Try to set javascript timeout on Client class
    if hasattr(Client, 'javascript_timeout'):
        Client.javascript_timeout = 5.0
        logger.info("Set Client.javascript_timeout to 5.0 seconds")
    
except Exception as e:
    logger.warning(f"Could not set JavaScript timeout: {e}")

# Patch the JavaScriptRequest class to use a longer default timeout
try:
    from nicegui.javascript_request import JavaScriptRequest
    
    # Store the original __init__ method
    original_init = JavaScriptRequest.__init__
    
    # Create a new __init__ that defaults to 5 second timeout
    def new_init(self, request_id, *, timeout=5.0):
        return original_init(self, request_id, timeout=timeout)
    
    # Replace the __init__ method
    JavaScriptRequest.__init__ = new_init
    logger.info("Successfully patched JavaScriptRequest timeout to 5.0 seconds")
    
except Exception as e:
    logger.warning(f"Could not patch JavaScript request timeout: {e}")

# NOT patched: Client.run_javascript. An `async def` wrapper used to be installed here
# to force the same 5s timeout, and it broke every FIRE-AND-FORGET call in the app --
# the header account switch (ui/layout.py) and TradingAgentsUI's post-save reload both
# stopped reloading the browser, so the account filter changed in the widget while every
# page body kept showing the previous account (2026-08 report).
#
# ui.run_javascript() returns an AwaitableResponse whose __init__ already schedules the
# send (nicegui/awaitable_response.py:21 -> _fire -> fire_and_forget), which is why a
# call that is deliberately not awaited still reaches the browser. Wrapping the method in
# a coroutine replaces that object with a bare coroutine; nobody awaits it, so the
# AwaitableResponse is never even constructed and the JavaScript is never enqueued.
#
# The wrapper bought nothing in exchange: ui.run_javascript passes `timeout=` explicitly
# on every call (nicegui/functions/javascript.py:24), so the wrapper's own default never
# applied. Call sites that need a longer timeout must pass it themselves:
#   await ui.run_javascript(code, timeout=5.0)
# See tests/test_ui_account_switch_reload.py, which fails if this comes back.



# Example 1: use a custom page decorator directly and putting the content creation into a separate function
@ui.page('/')
def index_page() -> None:
    logger.debug("[ROUTE] / - Loading overview page")
    with layout_render('Overview'):
        overview.content()

@ui.page('/marketanalysis')
def marketanalysis_page() -> None:
    logger.debug("[ROUTE] /marketanalysis - Loading market analysis page")
    with layout_render('Market Analysis'):
        marketanalysis.content()

@ui.page('/settings')
def settings_page() -> None:
    logger.debug("[ROUTE] /settings - Loading settings page")
    with layout_render('Settings'):
        settings.content()

@ui.page('/market_analysis/{analysis_id}')
def market_analysis_detail_page(analysis_id: int) -> None:
    logger.debug(f"[ROUTE] /market_analysis/{analysis_id} - Loading market analysis detail page")
    with layout_render(f'Market Analysis Detail'):
        market_analysis_detail.content(analysis_id)

@ui.page('/style/ruleset/{ruleset_id}')
def style_ruleset_view_page(ruleset_id: int) -> None:
    logger.debug(f"[ROUTE] /style/ruleset/{ruleset_id} - Loading structure view")
    with layout_render(f'Structure View - Ruleset {ruleset_id}'):
        style_view.ruleset_content(ruleset_id)

@ui.page('/style/{instance_id}')
def style_view_page(instance_id: int) -> None:
    logger.debug(f"[ROUTE] /style/{instance_id} - Loading O_STYLE view")
    with layout_render(f'Style View - Expert {instance_id}'):
        style_view.content(instance_id)

@ui.page('/rulesettest')
def rulesettest_page() -> None:
    logger.debug("[ROUTE] /rulesettest - Loading ruleset test page")
    # Get query parameters from the request
    from nicegui import app
    ruleset_id = None
    try:
        if hasattr(app, 'storage') and hasattr(app.storage, 'user'):
            # Try to get from query params - this depends on how NiceGUI exposes them
            pass
        # For now, we'll let the component handle URL extraction
    except:
        pass
    
    with layout_render('Ruleset Test'):
        rulesettest.content(ruleset_id)

@ui.page('/marketanalysishistory/{symbol}')
def market_analysis_history_page(symbol: str) -> None:
    logger.debug(f"[ROUTE] /marketanalysishistory/{symbol} - Loading market analysis history page")
    with layout_render(f'Market Analysis History - {symbol}'):
        marketanalysishistory.render_market_analysis_history(symbol)

@ui.page('/smartriskmanagerdetail/{job_id}')
def smart_risk_manager_detail_page(job_id: int) -> None:
    logger.debug(f"[ROUTE] /smartriskmanagerdetail/{job_id} - Loading Smart Risk Manager detail page")
    with layout_render(f'Smart Risk Manager Job #{job_id}'):
        smart_risk_manager_detail.content(job_id)

@ui.page('/activitymonitor')
async def activity_monitor_page() -> None:
    logger.debug("[ROUTE] /activitymonitor - Loading activity monitor page")
    with layout_render('Activity Monitor'):
        await activity_monitor.render()

@ui.page('/livetrades')
async def live_trades_page() -> None:
    logger.debug("[ROUTE] /livetrades - Loading live trades page")
    with layout_render('Live Trades'):
        await live_trades.content()

@ui.page('/tools')
def tools_page() -> None:
    logger.debug("[ROUTE] /tools - Loading tools page")
    with layout_render('Tools'):
        tools.content()

@ui.page('/portfolioallocation')
async def portfolio_allocation_page() -> None:
    logger.debug("[ROUTE] /portfolioallocation - Loading portfolio allocation page")
    with layout_render('Portfolio Allocation'):
        await portfolio_allocation.content()

STATICPATH = Path(__file__).parent / 'static'
FAVICO = (STATICPATH / 'favicon.ico')

# Get HTTP port from config
from ..config import HTTP_PORT
from .login import install_login
from .resilient_loop import UVICORN_LOOP

# The login: one ASGI middleware around the whole app, WebSocket included. Everything registered above, below or
# later is closed without the login cookie unless ui/login.py lists it as public.
# While no password is stored this also prints the setup code (first read of the login state, storage_secret() below).
login = install_login(app, HTTP_PORT)

# Register shutdown handler to log application stop
def on_shutdown():
    """Log application shutdown activity."""
    try:
        # Shutdown Instrument Auto Adder service
        from ..core.InstrumentAutoAdder import shutdown_instrument_auto_adder
        shutdown_instrument_auto_adder()
        logger.info("InstrumentAutoAdder service shutdown completed")
        
        from ..core.db import log_activity
        from ..core.types import ActivityLogSeverity, ActivityLogType
        
        log_activity(
            severity=ActivityLogSeverity.INFO,
            activity_type=ActivityLogType.APPLICATION_STATUS_CHANGE,
            description="BA2 Trade Platform stopped",
            data={
                "status": "stopped"
            },
            source_expert_id=None,
            source_account_id=None
        )
        logger.info("Application shutdown logged to activity monitor")
    except Exception as e:
        logger.warning(f"Failed to log application shutdown activity: {e}")

app.on_shutdown(on_shutdown)

# Configure NiceGUI with increased timeouts
ui.run(
    title="BA2 Trade Platform", 
    reload=False, 
    favicon=FAVICO,
    port=HTTP_PORT,
    # Increase reconnect timeout (this is the supported parameter in NiceGUI 2.24.1)
    reconnect_timeout=5.0,
    # Increase binding refresh interval to reduce pressure
    binding_refresh_interval=0.5,
    # Signs the session cookie behind app.storage.user (account filter persistence). Random, one per DB; since
    # the instances therefore differ, the cookie is named after the port: browsers share cookies between the
    # ports of a host, and each instance would otherwise discard and replace the others' session.
    storage_secret=login.storage_secret(),
    session_middleware_kwargs={'session_cookie': f'ba2_session_{HTTP_PORT}'},
    # Enable dark mode by default
    dark=True,
    # Keep listening when accepting one connection fails (see resilient_loop: prod 8081 lost its UI 2026-12-21)
    loop=UVICORN_LOOP,
    #uvicorn_logging_level=logging.DEBUG,
)