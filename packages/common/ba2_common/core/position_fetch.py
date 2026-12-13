"""The broker position-fetch failure, shared by GA-relevant and live-only code.

``PositionFetchFailed`` used to live in the manual allocator engine
(``ba2_common.core.portfolio_allocation``), which is GA-neutral (live page only). The trade
conditions and actions catch it too, and they run in every backtest, so the class lives
here, outside the neutral list. ``portfolio_allocation`` re-exports it unchanged: there is
ONE class, whichever module a caller imports it from.
"""


class PositionFetchFailed(RuntimeError):
    """The broker's position fetch FAILED (``get_positions()`` returned ``None``).

    Distinct from a genuinely flat account (``[]``). Conflating the two on
    2026-07-03 mass-closed 8 real open transactions during a DNS outage, which is
    why this is an exception rather than an empty dict.

    The live allocator service, the UI view-model, the trade conditions and the trade
    actions all raise and catch this same class.
    """
