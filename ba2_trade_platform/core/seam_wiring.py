"""Single seam-wiring entry point for the Phase 6 package migration (Task 7).

The live BA2TradePlatform now *consumes* the extracted ``ba2_common`` /
``ba2_providers`` / ``ba2_experts`` packages (the in-tree ``core`` /
``modules/dataproviders`` / ``modules/experts`` modules are re-export shims). The
packages are kept free of live-platform runtime dependencies (the DB engine, the
expert/account registries + instance caches, the LLM stack / ModelFactory, the
concrete data providers, the InstrumentAutoAdder, the indicator provider). Each of
those is exposed by the package as a *seam* (an injection point with a default that
either raises ``*NotConfigured`` or is a no-op); the live host supplies the
concrete implementation and installs it here, once, at startup.

``wire_all_seams()`` installs every seam. It is:

* **Called FIRST** in ``main.initialize_system()`` -- before the very first
  ``from ba2_trade_platform.core.db import ...`` and before the worker-queue /
  smart-risk-manager-queue / job-manager module imports, any of which may touch a
  seam at *import* time. (See ``main.py``: the wiring is inserted right after the
  ``logger`` / ``config`` imports and before the line-52 db import.)
* **Idempotent** -- guarded by a module-level flag under a lock, so tests / repeated
  startup paths can call it freely and only the first call does work.

Call order (locked by the Phase 6 re-plan):

1. ``ba2_common.core.db.configure_db(config.DB_FILE)`` -- point the package's lazy
   DB engine at the live sqlite path. The engine is built lazily inside
   ``get_engine()``; configuring here, before ``init_db()``, guarantees the live
   path is used.
2. ``ba2_common.core.instance_resolver.set_instance_resolver(LiveInstanceResolver())``
   -- so package interface code can turn an expert/account id (or a transaction)
   into a live instance via the retained live factory funcs + instance caches.
3. ``ba2_common.core.interfaces.set_llm_service(ModelFactoryLLMService())``
   (PACKAGE level -- ``set_llm_service`` lives on the ``ba2_common.core.interfaces``
   package ``__init__``, not the ``LLMServiceInterface`` submodule) -- so package
   expert code gets an LLM through the abstract interface without importing the live
   ModelFactory / langchain.
4. ``ba2_common.core.TradeConditions.set_provider_resolver(get_provider)`` -- route
   the package ``TradeConditions`` provider lookups through the live merge-shim
   ``modules.dataproviders.get_provider`` (live AI providers overlaid on the package
   registry). The live ``get_provider(category, provider_name, **kwargs)`` matches
   the resolver contract ``fn(category, name, **kw)`` exactly.
5. ``ba2_experts.set_instrument_auto_adder_hook(auto_add_instruments_hook)`` -- so
   the package Penny screening can queue screened symbols into the live
   ``InstrumentAutoAdder`` service without importing the live infra.
6. **ATR provider injection (pattern (a) -- RM constructor attribute).** The classic
   risk manager ``ba2_common.core.TradeRiskManagement`` threads its
   ``indicator_provider`` through its constructor and exposes a *no-setter* lazy
   singleton ``get_risk_management()`` (``_risk_management = TradeRiskManagement()``).
   We seed that singleton BEFORE first use with a provider-backed RM:
   ``RM._risk_management = RM.TradeRiskManagement(indicator_provider=
   get_default_indicator_provider())`` so ``position_sizing.get_latest_atr`` can
   resolve ATR through ``ba2_providers`` (which ``ba2_common`` never imports). Seeding
   only when the singleton has not already been built avoids clobbering a host that
   built it earlier.

7. **Market-condition gates (per EXPERT, setting ``market_condition_profile``).** A
   ``PerInstanceMarketConditionResolver`` is installed unconditionally; building it reads no
   settings, opens no cache and certifies nothing. The FIRST expert whose setting names a
   profile pays the split certification (once per cache root) and gets its own resolver, cached
   under ``(instance id, profiles)``; an expert with an empty setting -- every existing instance
   -- gets none, and its market leaves read ``no_context`` exactly as before this feature
   existed. DECISION (2026-09-16): a certification failure does NOT stop startup -- exits and
   protective-order handling must keep running; that expert gets an ``UncertifiedSourceResolver``
   instead, refusing every gated entry with the certification summary as its reason (one ERROR,
   one WARNING per field on evaluation). The retired ``BA2_MARKET_CONDITION_PROFILE`` variable is
   checked here and a set value FAILS startup: nothing reads it any more, and leaving it to say
   nothing would let an operator believe a stale export still gates the platform.

After ``wire_all_seams()`` returns, ``init_db()`` runs and hits the engine the
DB seam configured.
"""
from __future__ import annotations

import threading


from ..logger import logger

_wired = False
_lock = threading.Lock()


def live_estimates_source_from_settings() -> str:
    """The live estimates source: the stored ``data_provider_estimates`` app setting, else its DECLARED default."""
    from ba2_common.config import get_app_setting
    from ba2_common.core.estimates_source import ESTIMATES_SETTING_KEY

    from .app_settings import app_setting_default
    stored = get_app_setting(ESTIMATES_SETTING_KEY)
    return stored if stored else app_setting_default(ESTIMATES_SETTING_KEY)



def _register_live_chain_readers() -> None:
    """Register each live option source's chain reader with ba2_common (which may not import providers).

    An ImportError here must NOT abort startup (no iv gate may cost the platform its exits): it is
    logged as ONE WARNING and the source is registered with a factory that serves a refusing reader
    naming the import failure, so iv gates refuse with that reason and everything else runs."""
    from ba2_common.core.market_condition_iv_live import register_live_chain_reader

    try:
        from ba2_providers.market_conditions.av_live_chain import make_reader
    except ImportError as e:
        reason = (f"market-condition profile iv-v1: the live Alpha Vantage chain reader could not be "
                  f"imported ({type(e).__name__}: {e}); its gates refuse every live entry")
        logger.warning(reason)

        def make_reader(profile, **_kw):
            from ba2_common.core.market_condition_readers import LiveUnavailableMarketConditionReader

            return LiveUnavailableMarketConditionReader(profile, reason)

    register_live_chain_reader("alphavantage", make_reader)

    # TASTYTRADE market data (app setting iv_live_chain_source = tastytrade, app-level market-data credentials):
    # the reader only reads what the capture job cached between the prior close and the next open; building
    # it reads two settings and makes no call.
    try:
        from ..modules.dataproviders.options.iv_chain_prefetch import make_tastytrade_chain_reader
    except ImportError as e:
        tt_reason = (f"market-condition profile iv-v1: the live TastyTrade chain reader could not be imported "
                     f"({type(e).__name__}: {e}); its gates refuse every live entry")
        logger.warning(tt_reason)

        def make_tastytrade_chain_reader(profile, **_kw):
            from ba2_common.core.market_condition_readers import LiveUnavailableMarketConditionReader

            return LiveUnavailableMarketConditionReader(profile, tt_reason)

    register_live_chain_reader("tastytrade", make_tastytrade_chain_reader)


def _claim_staged_order(order_id: int) -> bool:
    from .TradeManager import claim_staged_for_withdrawal      # at call time: startup must not import it this early
    return claim_staged_for_withdrawal(order_id)


def _release_staged_order(order_id: int) -> None:
    from .TradeManager import _release_dependent_submit
    _release_dependent_submit(order_id)


def wire_all_seams() -> None:
    """Inject every live implementation into the package seams. Idempotent.

    Safe to call more than once (and from tests): the first call wires, later calls
    are no-ops. Must be called before any DB / provider / expert / LLM / instance
    resolution.
    """
    global _wired
    with _lock:
        if _wired:
            return

        import ba2_trade_platform.config as config

        # 1) DB seam: point the package engine at the live sqlite path. The engine
        #    is lazy, so this only records the path; get_engine() builds it later.
        from ba2_common.core import db

        db.configure_db(config.DB_FILE)

        # 2) Instance resolver: expert/account id (or transaction) -> live instance.
        from ba2_common.core.instance_resolver import set_instance_resolver

        from .instance_registry import LiveInstanceResolver

        set_instance_resolver(LiveInstanceResolver())

        # 3) LLM service (PACKAGE-level set_llm_service on ba2_common.core.interfaces).
        from ba2_common.core.interfaces import set_llm_service

        from .llm_service import ModelFactoryLLMService

        set_llm_service(ModelFactoryLLMService())

        # 4) TradeConditions provider resolver -> live merge-shim get_provider
        #    (package registry overlaid with the 3 live AI providers).
        from ba2_common.core import TradeConditions

        from ..modules.dataproviders import get_provider

        TradeConditions.set_provider_resolver(get_provider)
        #    ... and the HISTORY its data conditions read is the account's own (ohlcv_history_source),
        #    not a vendor named in the condition.
        from .account_history import history_provider_for_account

        TradeConditions.set_account_history_provider_resolver(history_provider_for_account)

        # 4b) Per-account live OHLCV history source (plan 2026-10-24-history-source-task11): the expert bundle's
        #     OHLCV provider and the classic RM's ATR provider follow the expert's account setting.
        from ba2_common.core import TradeRiskManagement as _rm_module
        from ba2_common.core.backtest_context import set_live_history_resolver

        from . import account_history

        set_live_history_resolver(account_history.history_spec_for_expert)

        # 4c) Which provider answers the ESTIMATE methods of fundamentals_details() live: the app setting
        #     data_provider_estimates (declared default fmp). A backtest names its own source instead.
        from ba2_common.core.estimates_source import set_live_estimates_source_resolver

        set_live_estimates_source_resolver(live_estimates_source_from_settings)
        _rm_module.set_indicator_provider_resolver(account_history.indicator_provider_for_expert)

        # 4d) The option circuit breaker (peak equity + stand-down) is stored per expert, so a restart after a
        #     trip does not resume trading.
        from ba2_common.core.OptionRiskManagement import set_breaker_store

        from .option_breaker_store import DbBreakerStore

        set_breaker_store(DbBreakerStore())

        # 4e) A close withdraws a staged stop only once the submitter that may be sending it is done.
        from ba2_common.core.interfaces.AccountInterface import set_staged_order_claim

        set_staged_order_claim(_claim_staged_order, _release_staged_order)

        # 5) Instrument auto-adder hook (Penny screening queues symbols via ba2_experts).
        import ba2_experts

        from .seam_helpers import auto_add_instruments_hook

        ba2_experts.set_instrument_auto_adder_hook(auto_add_instruments_hook)

        # 6) ATR provider injection (pattern (a)): seed the classic-RM no-setter
        #    singleton with a provider-backed RM before first use. Only seed if the
        #    singleton has not already been built, to avoid clobbering an existing one.
        try:
            import ba2_common.core.TradeRiskManagement as RM

            if getattr(RM, "_risk_management", None) is None:
                from .seam_helpers import get_default_indicator_provider

                RM._risk_management = RM.TradeRiskManagement(
                    indicator_provider=get_default_indicator_provider()
                )
        except Exception as e:  # pragma: no cover - defensive; ATR sizing degrades gracefully
            logger.warning(f"ATR indicator-provider injection skipped: {e}")

        # 7) Market-condition entry gates: ONE dispatching resolver for the process, which
        #    resolves each evaluation through the EXPERT INSTANCE's own
        #    ``market_condition_profile`` setting (plan Task 12). Installing it is free -- no
        #    settings read, no cache open, no certification -- and an expert with an empty
        #    setting (every existing instance) is served no context at all, so this is inert
        #    until a profile is actually configured. See step 7 in the module docstring.
        from ba2_common.core.market_condition_live import (
            PerInstanceMarketConditionResolver,
            assert_profile_env_retired,
        )

        # A stale ``BA2_MARKET_CONDITION_PROFILE`` export must not pass silently: it is read
        # nowhere now, so the platform would run on whatever the settings rows hold while the
        # operator believed the variable decided.
        assert_profile_env_retired()
        market_condition_resolver = PerInstanceMarketConditionResolver()
        TradeConditions.set_market_condition_context_resolver(market_condition_resolver)
        # The live reader of CHAIN-profile gates (iv-v1) trained on the Alpha Vantage store. Registering
        # it reads nothing and calls nothing; it is only ever BUILT for an expert whose setting names
        # iv-v1 with option source alphavantage. Silent on purpose (no new INFO line for anyone else).
        _register_live_chain_readers()
        logger.info(
            "Market-condition context resolver installed (per expert instance, setting "
            "market_condition_profile; no data is served for an expert whose setting is empty)"
        )

        # 8) Stuck provisional daily bars (AMD/INTC/MU, 2026-10-05): replace a one-tick snapshot by
        #    the vendor's final bar before the guarded top-up; refusals reach the Activity Log.
        #    Live process only -- the test platform / backtests never wire seams.
        from ..modules.dataproviders.ohlcv_provisional import install as install_provisional_repair

        install_provisional_repair()

        # 9) Undecided stock splits: no automatic order on the old share count (the hook of ``submit_order``).
        from ba2_common.core.stock_splits import set_live_split_state

        from . import split_day

        set_live_split_state(question=split_day.open_question, refusal=split_day.order_refusal)

        _wired = True
        logger.info(
            "All ba2_common/providers/experts seams wired to live implementations"
        )
