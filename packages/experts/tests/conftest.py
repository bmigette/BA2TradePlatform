import os, tempfile, pathlib
import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolated_db():
    """Point ba2_common's DB seam at a throwaway sqlite for the whole test session."""
    tmp = pathlib.Path(tempfile.mkdtemp()) / "test.sqlite"
    from ba2_common.core import db
    db.configure_db(str(tmp))   # defined in Task 3
    db.init_db()
    yield


@pytest.fixture(autouse=True)
def _reset_deterministic_scorer_caches():
    """The DeterministicScorer OHLCV caches are process-global; a test that fills them must not
    leak a frame into the next one (test order must not matter)."""
    from ba2_experts.DeterministicScorer import data
    data.reset_caches()
    yield
    data.reset_caches()

@pytest.fixture(autouse=True)
def _fresh_fmp_state():
    """The shared FMP pauses and the dead-endpoint ledger are process-wide (that is their point): one test's
    must not make the next one wait. By attribute, on the live module: a test reloads it."""
    import ba2_providers.fmp_common as fc
    fc._GATE_UNTIL = fc._ERROR_GATE_UNTIL = 0.0
    fc._FAIL_FAST_LEDGER.clear()
    yield
