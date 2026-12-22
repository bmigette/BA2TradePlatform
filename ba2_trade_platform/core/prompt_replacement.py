"""Send a cancel-and-replace exit as soon as the broker confirms the cancel.

WHY. Changing a stop or take-profit on Alpaca cancels the resting order and stages its replacement WAITING_TRIGGER; only the account
refresh (every 5 minutes) used to submit it. Prod 2026-12-04..15: 13 replacements, 25 to 297 s with no resting stop, median 112 s,
8 of them five minutes after the open.

HOW. ``start`` watches the cancelled legs from a short-lived daemon thread. When the broker reports them ended, it runs the refresh's
own submission code (``TradeManager._check_all_waiting_trigger_orders``) for that ONE order: same sizing, same released-quantity gate,
same single-submitter claim, same recovery when the broker refuses. Whatever is not settled within ``WATCH_SECONDS`` is left as it was:
the row is still WAITING_TRIGGER and the refresh owns it, exactly as before this module existed.
"""
import threading
import time
from typing import Dict, List, Optional

from ..logger import logger
from .db import get_instance
from .models import TradingOrder
from .types import OrderStatus

#: Tests switch it off (tests/conftest.py): a thread doing DB work must not outlive its test.
ENABLED = True
#: How long one replacement is watched, and the pauses between two questions (the last one repeats). Most cancels are confirmed
#: within a second; the growing pauses keep a slow one from eating Alpaca's 200 requests a minute.
WATCH_SECONDS = 30.0
POLL_PAUSES = (0.5, 1.0, 2.0, 4.0)
#: How many replacements are watched at the same time (a rule pass can move twenty stops); the others queue.
MAX_WATCHERS = 3

_WORKERS: Dict[int, threading.Thread] = {}
_GUARD = threading.Lock()
_SLOTS = threading.BoundedSemaphore(MAX_WATCHERS)


class LeaveToRefresh(Exception):
    """This case has rules of its own in the account refresh: stop watching, the refresh decides."""


def start(account, order_id: int, parent_ids: List[int]) -> None:
    """Watch replacement ``order_id`` staged behind the cancel of ``parent_ids`` (one worker per order). Never raises."""
    if not ENABLED:
        return
    with _GUARD:
        if order_id in _WORKERS:
            return
        worker = threading.Thread(target=_work, args=(account, order_id, list(parent_ids)),
                                  name=f"prompt-replacement-{order_id}", daemon=True)
        _WORKERS[order_id] = worker
        try:
            worker.start()
        except RuntimeError as e:
            _WORKERS.pop(order_id, None)
            logger.warning(f"Replacement exit {order_id}: no watcher could be started ({e}); the next refresh submits it")


def join(timeout: Optional[float] = None) -> None:
    """TEST HOOK: wait for the running workers."""
    with _GUARD:
        workers = list(_WORKERS.values())
    for w in workers:
        w.join(timeout)


def _work(account, order_id: int, parent_ids: List[int]) -> None:
    try:
        with _SLOTS:
            run(account, order_id, parent_ids)
    except Exception as e:  # noqa: BLE001 -- the refresh sweep still owns the row; say why the fast path failed
        logger.error(f"Replacement exit {order_id}: the fast submission failed ({e}); the next refresh submits it",
                     exc_info=True)
    finally:
        with _GUARD:
            _WORKERS.pop(order_id, None)


def _cancels_settled(account, parent_ids: List[int]) -> bool:
    """Adopt the broker's word on the legs still PENDING_CANCEL; True when none of them is pending any more.

    ``LeaveToRefresh`` for an order the broker does not know, and for a leg that SOLD shares before its cancel landed: the
    refresh folds that partial fill into the transaction, and two threads doing it could count it twice."""
    settled = True
    for pid in parent_ids:
        leg = get_instance(TradingOrder, pid)
        if leg is None or leg.status != OrderStatus.PENDING_CANCEL:
            continue
        broker_order, absent = account._get_broker_order_or_absent(leg.broker_order_id)
        if absent or broker_order is None:
            raise LeaveToRefresh(f"the broker does not know order {pid}")
        if broker_order.filled_qty and float(broker_order.filled_qty) > 0:
            raise LeaveToRefresh(f"order {pid} sold {broker_order.filled_qty} share(s) before its cancel")
        if broker_order.status not in OrderStatus.get_terminal_statuses():
            settled = False
            continue
        account._write_pending_cancel_result(pid, broker_order.status, broker_order)
    return settled


def run(account, order_id: int, parent_ids: List[int], *, manager=None, sleep=time.sleep, clock=time.monotonic,
        seconds: float = WATCH_SECONDS) -> bool:
    """Watch and submit; True when the replacement left WAITING_TRIGGER within ``seconds`` (sent, dropped or refused)."""
    began, asked = clock(), 0
    while True:
        try:
            if _cancels_settled(account, parent_ids):
                if manager is None:
                    from .TradeManager import get_trade_manager
                    manager = get_trade_manager()
                manager._check_all_waiting_trigger_orders(only_order_ids={order_id})
        except LeaveToRefresh as e:
            logger.warning(f"Replacement exit {order_id}: {e}; the next refresh settles it")
            return False
        except Exception as e:  # noqa: BLE001 -- one failed question (timeout, 5xx) must not end the watch
            logger.warning(f"Replacement exit {order_id}: could not settle the cancel yet ({type(e).__name__}: {e})")
        row = get_instance(TradingOrder, order_id)
        if row.status != OrderStatus.WAITING_TRIGGER:
            logger.info(f"Replacement exit {order_id} is {row.status} {clock() - began:.1f} s after its "
                        f"predecessor's cancel was sent")
            return True
        if clock() - began >= seconds:
            logger.warning(f"Replacement exit {order_id} ({row.symbol}) still waits for the cancel of order(s) {parent_ids} "
                           f"after {seconds:.0f} s; the next refresh submits it")
            return False
        sleep(POLL_PAUSES[min(asked, len(POLL_PAUSES) - 1)])
        asked += 1
