"""The Alpaca history store can live outside the instance cache folder.

Each live instance runs with its own ``--cache-folder`` (prod, options), but the Alpaca history build is one
machine-wide store: ``native_cache.PROVIDER_FOLDERS`` maps a provider name to its folder, and every path the
store uses (bar files, ``_meta``, locks, the provider's ``cache_folder``) resolves through it. Unset (backtests,
GA workers) the store stays ``<CACHE_FOLDER>/AlpacaHistoryOHLCVProvider``.
"""

import os

import pandas as pd
import pytest

from ba2_common.core import native_cache

PROVIDER = "AlpacaHistoryOHLCVProvider"


@pytest.fixture
def shared_store(tmp_path):
    shared = str(tmp_path / "shared" / PROVIDER)
    native_cache.PROVIDER_FOLDERS[PROVIDER] = shared
    yield shared
    native_cache.PROVIDER_FOLDERS.pop(PROVIDER, None)


def test_unset_override_keeps_the_cache_folder_layout():
    assert PROVIDER not in native_cache.PROVIDER_FOLDERS
    assert native_cache.provider_dir(PROVIDER) == os.path.join(native_cache.CACHE_FOLDER, PROVIDER)
    from ba2_providers.ohlcv.alpaca_history import live_state
    assert live_state.cache_dir() == os.path.join(native_cache.CACHE_FOLDER, PROVIDER)


def test_override_routes_every_store_path(shared_store):
    from ba2_providers.ohlcv.alpaca_history import live_state
    from ba2_providers.ohlcv.AlpacaHistoryOHLCVProvider import AlpacaHistoryOHLCVProvider

    assert native_cache.provider_dir(PROVIDER) == shared_store
    assert live_state.cache_dir() == shared_store
    assert AlpacaHistoryOHLCVProvider().cache_folder == shared_store

    df = pd.DataFrame({"Date": pd.to_datetime(["2026-12-01"]), "Open": [1.0], "High": [1.0], "Low": [1.0],
                       "Close": [1.0], "Volume": [1], "effective_date": pd.to_datetime(["2026-12-01"], utc=True)})
    native_cache.write_timeseries(PROVIDER, "ZZZ", "1d", df)
    path = native_cache.find_timeseries_path(PROVIDER, "ZZZ", "1d")
    assert path == os.path.join(shared_store, "ZZZ_1d.parquet")
    assert not os.path.exists(os.path.join(native_cache.CACHE_FOLDER, PROVIDER, "ZZZ_1d.parquet"))


def test_override_leaves_other_providers_alone(shared_store):
    assert native_cache.provider_dir("FMPOHLCVProvider") == os.path.join(native_cache.CACHE_FOLDER, "FMPOHLCVProvider")
