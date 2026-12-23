import os
import warnings
import argparse

def parse_arguments():
    """Parse command-line arguments for configuration overrides."""
    # Import config here to get default values, but avoid triggering db initialization
    import ba2_trade_platform.config as config
    
    parser = argparse.ArgumentParser(
        description='BA2 Trade Platform - Algorithmic Trading Platform',
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    
    parser.add_argument(
        '--db-file',
        type=str,
        default=config.DB_FILE,
        help='Path to the SQLite database file'
    )
    
    parser.add_argument(
        '--cache-folder',
        type=str,
        default=config.CACHE_FOLDER,
        help='Path to the cache folder for temporary data'
    )
    
    parser.add_argument(
        '--alpaca-history-folder',
        type=str,
        default=config.ALPACA_HISTORY_FOLDER,
        help='The Alpaca history store (one per machine, shared by every instance whatever its --cache-folder)'
    )

    parser.add_argument(
        '--log-folder',
        type=str,
        default=config.LOG_FOLDER,
        help='Path to the log folder'
    )
    
    parser.add_argument(
        '--port',
        type=int,
        default=config.HTTP_PORT,
        help='HTTP port for the web interface'
    )

    parser.add_argument(
        '--reset-ui-password',
        action='store_true',
        help='Clear the web UI password stored in --db-file and exit without starting the platform; '
             'the next visit shows the setup page'
    )
    
    return parser.parse_args()

def startup_db_maintenance():
    """Trim the activity log, then VACUUM if enough space is actually reclaimable.

    NEVER RAISES — ``run_startup_maintenance`` absorbs and logs every failure, because a
    housekeeping problem must not stop the platform from trading.

    The purge goes through ``core.cleanup.cleanup_activity_logs``, the SAME function the
    Settings -> Cleanup tab calls: one implementation of activity-log retention, two
    callers.

    WHERE THIS MUST RUN, and why it is a module-level function rather than four lines
    inline: ``VACUUM`` takes an EXCLUSIVE lock on the whole database and cannot run
    inside a transaction. It has to happen after ``wire_all_seams()`` (which configures
    the engine) and ``init_db()`` (which guarantees the table exists), and before ANY of
    the job manager, the worker queue, the Smart-RM queue, the instrument auto-adder or
    the UI exist to want a write. ``tests/test_startup_db_maintenance.py`` pins that
    ordering against this file.
    """
    from ba2_common.core.db_maintenance import run_startup_maintenance
    from ba2_trade_platform.core.cleanup import cleanup_activity_logs

    return run_startup_maintenance(
        lambda days_to_keep: cleanup_activity_logs(days_to_keep=days_to_keep))


def initialize_system():
    """Initialize the system components."""
    from ba2_trade_platform.logger import logger
    import ba2_trade_platform.config as config
    from ba2_trade_platform.version import APP_VERSION

    # A MAINTENANCE switch of the OHLCV top-up must not be set in a live app's environment.
    from ba2_common.core.interfaces.MarketDataProviderInterface import live_environment_warnings
    for _w in live_environment_warnings():
        logger.warning(_w)

    # Print the running build up-front so it's unambiguous which version/instance is
    # live (port + db) — the editable install means a process keeps the code it was
    # started with until restarted, so this is the source of truth for "what's running".
    logger.info(
        f"========== BA2 Trade Platform v{APP_VERSION} starting "
        f"(port {config.HTTP_PORT}, db {config.DB_FILE}) =========="
    )

    # Phase 6: wire the extracted-package seams (ba2_common / ba2_providers /
    # ba2_experts) to the live implementations BEFORE any DB / provider / expert /
    # LLM / instance resolution. This MUST precede the core.db import below and the
    # worker-queue / smart-risk-manager-queue / job-manager imports, any of which
    # may touch a seam at import time. wire_all_seams() is idempotent.
    logger.info("Wiring ba2_common/providers/experts seams...")
    from ba2_trade_platform.core.seam_wiring import wire_all_seams
    wire_all_seams()

    # Cross-interval basis: one line at startup and one per day naming the intraday cache files that are
    # stale-marked (their reads/writes refuse) or rebased by the repair tool, so a failed chart / tool call that
    # reads such a file is explained in this log. Daily bars are never affected.
    try:
        from ba2_common.core import native_cache as _nc
        from ba2_common.core.split_basis import start_intraday_state_reporter
        start_intraday_state_reporter(os.path.join(_nc.CACHE_FOLDER, "FMPOHLCVProvider"), logger.info)
    except Exception as e:
        logger.warning(f"intraday cache state reporter not started: {e}")

    # Relocate the app/UI (ba2_trade_platform) file logs next to THIS instance's DB — the
    # same <db folder>/logs that wire_all_seams()->configure_db() points ba2_common at — so
    # all of an instance's logs live together in its data folder (e.g. the prod state folder),
    # not in the code repo's logs/ dir shared across every instance. Mirrors ba2_common.
    try:
        from ba2_trade_platform.logger import reconfigure_file_logging as _reconfigure_app_logs
        _reconfigure_app_logs(os.path.join(os.path.dirname(os.path.abspath(config.DB_FILE)), "logs"))
        logger.info(f"App logs relocated next to DB: {os.path.join(os.path.dirname(os.path.abspath(config.DB_FILE)), 'logs')}")
    except Exception as e:
        logger.warning(f"could not relocate app logs next to DB: {e}")

    # Import these after config has been updated from command-line args
    logger.info("Loading database module...")
    from ba2_trade_platform.core.db import init_db, get_db

    logger.info("Loading worker queue module...")
    from ba2_trade_platform.core.WorkerQueue import initialize_worker_queue

    logger.info("Loading smart risk manager queue module...")
    from ba2_trade_platform.core.SmartRiskManagerQueue import initialize_smart_risk_manager_queue

    logger.info("Loading job manager module (importing experts, TradingAgents, langchain...)...")
    from ba2_trade_platform.core.JobManager import get_job_manager
    
    logger.info("Initializing BA2 Trade Platform...")
    
    # Create log folder if not exists
    os.makedirs(config.LOG_FOLDER, exist_ok=True)
    
    # Create cache folder if not exists
    os.makedirs(config.CACHE_FOLDER, exist_ok=True)
    
    # Create database folder if not exists
    db_dir = os.path.dirname(config.DB_FILE)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    
    logger.info(f"Using database file: {config.DB_FILE}")
    logger.info(f"Using cache folder: {config.CACHE_FOLDER}")
    logger.info(f"Using Alpaca history store: {config.ALPACA_HISTORY_FOLDER}")
    logger.info(f"Using log folder: {config.LOG_FOLDER}")
    logger.info(f"Web interface will start on port: {config.HTTP_PORT}")
    
    # Initialize database. The allocator TP/SL tables are declared IN-TREE (ba2_common's
    # init_db cannot import them), so register them with the shared metadata first: create_all
    # then builds them on any database. See core/allocator_protection_models.py.
    import ba2_trade_platform.core.allocator_protection_models  # noqa: F401
    # Same for the stored page snapshots (Account Growth / allocator dividends / FMP dividend histories).
    import ba2_trade_platform.core.growth_snapshot_models  # noqa: F401
    # And the state of a stock split of an open position.
    import ba2_trade_platform.core.position_split_models  # noqa: F401
    init_db()

    # Housekeeping, FIRST and alone. The activity-log purge is cheap; the conditional
    # VACUUM that follows it takes an EXCLUSIVE lock on the entire database and cannot
    # run inside a transaction, so it must happen while this process is still
    # single-threaded with respect to the DB: after wire_all_seams()+init_db() (the
    # engine exists and the schema is there), and BEFORE force_sync_all_transactions(),
    # the job manager, the worker queue, the Smart-RM queue, the instrument auto-adder
    # and the UI -- every one of which writes. Nothing above this line has scheduled
    # work: the imports above only import, and init_db()'s activity-log worker thread
    # is idle because nothing has queued an entry yet.
    logger.info("Running startup database maintenance...")
    startup_db_maintenance()

    # Force sync all transactions based on current order states
    # This ensures transaction states are correct after restart
    logger.info("Force syncing all transactions based on order states...")
    from ba2_trade_platform.core.TradeManager import get_trade_manager
    trade_manager = get_trade_manager()
    trade_manager.force_sync_all_transactions()

    # Initialize and start job manager for scheduled analysis
    logger.info("Starting job manager for scheduled analysis...")
    job_manager = get_job_manager()
    
    # Clear any running analysis from previous session
    job_manager.clear_running_analysis_on_startup()
    
    # Execute account refresh as an immediate background job (non-blocking)
    job_manager.execute_account_refresh_immediately()
    
    job_manager.start()

    # Live input capture (spec step 2). BEFORE the worker queue: the queue starts
    # worker threads that begin executing persisted tasks immediately, and an
    # analysis that starts before the store is installed is simply not recorded.
    # After init_db() because the on/off switch is an AppSetting. Off by default:
    # with replay_capture_enabled=false this installs nothing and every tap stays
    # a passthrough.
    logger.info("Initializing replay capture...")
    from ba2_trade_platform.core.replay_capture import initialize_replay_capture
    initialize_replay_capture()

    # Background warm service (spec step 4). AFTER replay capture (its batch-end
    # hook resolves what the CAPTURED analyses declared) and after the JobManager
    # started (it registers the post-close warm on that scheduler). Off by default:
    # with warm_enabled=false this creates the settings rows and nothing else.
    logger.info("Initializing warm service...")
    from ba2_trade_platform.core.warm_service import initialize_warm_service
    initialize_warm_service(job_manager=job_manager)

    # Initialize worker queue system
    logger.info("Initializing worker queue system...")
    initialize_worker_queue()
    
    # Initialize Smart Risk Manager queue system
    logger.info("Initializing Smart Risk Manager queue system...")
    initialize_smart_risk_manager_queue()
    
    # Initialize Instrument Auto Adder service
    logger.info("Initializing Instrument Auto Adder service...")
    from ba2_trade_platform.core.InstrumentAutoAdder import get_instrument_auto_adder
    get_instrument_auto_adder()  # This starts the service

    logger.info("BA2 Trade Platform initialization complete")
    
    # Log application startup activity
    try:
        from ba2_trade_platform.core.db import log_activity
        from ba2_trade_platform.core.types import ActivityLogSeverity, ActivityLogType
        import platform
        import sys
        
        log_activity(
            severity=ActivityLogSeverity.INFO,
            activity_type=ActivityLogType.APPLICATION_STATUS_CHANGE,
            description="BA2 Trade Platform started successfully",
            data={
                "status": "started",
                "python_version": sys.version,
                "platform": platform.platform(),
                "database": config.DB_FILE,
                "port": config.HTTP_PORT
            },
            source_expert_id=None,
            source_account_id=None
        )
        logger.info("Application startup logged to activity monitor")
    except Exception as e:
        logger.warning(f"Failed to log application startup activity: {e}")

# "__main__" only: a child process spawned by multiprocessing re-imports this file as "__mp_main__" and must never start a second
# platform (scheduler, worker queue) on the live DB. NiceGUI needs "__mp_main__" for reload=True, which this app never uses.
if __name__ == "__main__":
    # Parse command-line arguments FIRST, before any imports that trigger initialization
    args = parse_arguments()

    # A forgotten UI password: edit that one row and stop, before anything is configured or started.
    if args.reset_ui_password:
        import sys
        from ba2_trade_platform.core.ui_login import reset_ui_password
        sys.exit(reset_ui_password(args.db_file))
    
    # Import config module and update with command-line arguments
    import ba2_trade_platform.config as config
    config.DB_FILE = args.db_file
    config.CACHE_FOLDER = args.cache_folder
    config.LOG_FOLDER = args.log_folder
    config.HTTP_PORT = args.port

    # Propagate the --db-file / --cache-folder overrides to ba2_common so the
    # shared packages follow them too: ba2_providers reads ba2_common.config.
    # CACHE_FOLDER at call-time (not the live config), and any ba2_common.config.
    # DB_FILE reads must match. configure_db(config.DB_FILE) (in seam_wiring)
    # already repoints the engine; this keeps the module-level constants in sync.
    import ba2_common.config as _cc
    _cc.DB_FILE = args.db_file
    _cc.CACHE_FOLDER = args.cache_folder
    # The Alpaca history build is ONE machine-wide store, not per instance: prod/options run with their own
    # --cache-folder, and their accounts' history reads and top-ups must reach the same build as dev's.
    config.ALPACA_HISTORY_FOLDER = args.alpaca_history_folder
    from ba2_common.core import native_cache as _native_cache
    _native_cache.PROVIDER_FOLDERS["AlpacaHistoryOHLCVProvider"] = args.alpaca_history_folder
    
    # Suppress NiceGUI RuntimeWarning for unawaited coroutines in input.py
    # This is expected behavior in NiceGUI when synchronously updating input values
    warnings.filterwarnings('ignore', message='coroutine.*was never awaited', category=RuntimeWarning, module='nicegui.elements.input')
    
    initialize_system()
    
    # Start the UI
    import ba2_trade_platform.ui.main