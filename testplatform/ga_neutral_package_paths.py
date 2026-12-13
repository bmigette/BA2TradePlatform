# Paths under `packages/` whose changes CANNOT affect GA / backtest results.
#
# `tools/check_package_versions.py` requires that a diff touching `packages/<pkg>/` (a) bumps that
# package's PACKAGE_VERSION, and (b) EITHER raises `testplatform/required_package_versions.py` for
# the package (or bumps TEST_APP_VERSION) OR touches only paths matched here. Listing a path is
# therefore the reviewed, in-diff statement "workers need not take this change".
#
# HOW TO ADD: append a glob (fnmatch syntax, `/` separators, `*` also crosses `/`) in a REVIEWED
# change. The guard judges the same diff with the BASE's list, so the edit itself needs
# `--allow-neutral-change` by hand; in CI the `ga-neutral-reviewed` PR label, or a
# `GA-Neutral-Reviewed: <reason>` trailer in a pushed commit message. In the commit message say in the commit message why the code is unreachable from the GA /
# backtest path (e.g. broker-only module never imported by the backtest engine). Prefer a narrow
# glob for one module over a wide one; never list a module the backtest engine imports.
#
# Read by TEXT (ast.literal_eval), never imported: keep it a plain list of str literals.
GA_NEUTRAL_GLOBS = [
    "packages/common/ba2_common/core/ibkr_*.py",
    "packages/common/ba2_common/core/protective_legs.py",
    # TastyTrade share-class symbol spelling (BRK.B <-> BRK/B): imported only by the live TastyTradeAccount adapter.
    "packages/common/ba2_common/core/tastytrade_symbols.py",
    # the manual portfolio allocator (live page only; no backtest or GA trial calls compute_allocation)
    "packages/common/ba2_common/core/portfolio_allocation.py",
    # its DB store: imported only by the live app (allocator service/page, portfolio service), never by
    # the backtest engine or a GA trial. (PositionFetchFailed, which backtest code catches, lives in the
    # GA-relevant position_fetch.py, not here.)
    "packages/common/ba2_common/core/portfolio_allocation_store.py",
    "packages/common/tests/test_ibkr_*.py",
    # (PennyMomentumTrader/data_gathering.py is deliberately NOT listed, although the GA never runs the
    # expert: ba2_experts/__init__ imports PennyMomentumTrader, whose __init__ imports data_gathering, so
    # every GA process executes its module-level code.)
    # (Alpaca history live_fetch / live_topup / corporate_actions are deliberately NOT listed: GA-relevant
    # AlpacaHistoryOHLCVProvider and live_backfill import them, even if lazily and keyless-unreachable; the
    # entry-point guard test_package_versions_entry_points forbids a neutral module behind a GA entry point.)
    # Tests, docs and READMEs never ship to GA code paths.
    "packages/*/tests/*",
    "packages/*/test_files/*",
    "packages/*/docs/*",
    "packages/*/README.md",
    "packages/*/*.md",
]
