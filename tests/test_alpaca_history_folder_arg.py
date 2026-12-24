"""Every live instance shares the ONE Alpaca history store, whatever its --cache-folder.

Prod (8081) and options (8082) run with their own --cache-folder; on 2026-12-18 that made their Alpaca history
reads look in an empty ``<their cache>/AlpacaHistoryOHLCVProvider`` and every history read failed."""

import importlib.util
import os
import sys

import ba2_trade_platform.config as config
from ba2_common.config import CACHE_FOLDER as COMMON_CACHE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _parse(argv):
    spec = importlib.util.spec_from_file_location("ba2_main_for_test", os.path.join(ROOT, "main.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # top level only defines functions; the startup block needs __main__
    old = sys.argv
    sys.argv = ["main.py", *argv]
    try:
        return mod.parse_arguments()
    finally:
        sys.argv = old


def test_default_store_is_the_machine_wide_one():
    assert config.ALPACA_HISTORY_FOLDER == os.environ.get(
        "ALPACA_HISTORY_FOLDER", os.path.join(COMMON_CACHE, "AlpacaHistoryOHLCVProvider"))


def test_cache_folder_does_not_move_the_alpaca_store(tmp_path):
    args = _parse(["--cache-folder", str(tmp_path / "prod-cache")])
    assert args.cache_folder == str(tmp_path / "prod-cache")
    assert args.alpaca_history_folder == config.ALPACA_HISTORY_FOLDER


def test_store_can_be_set_explicitly(tmp_path):
    args = _parse(["--alpaca-history-folder", str(tmp_path / "store")])
    assert args.alpaca_history_folder == str(tmp_path / "store")
