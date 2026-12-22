"""One press, one action: the double-click guard of a dialog button that sends an order.

NiceGUI runs synchronous handlers one after the other, so a second click made while the first is
still talking to the broker is delivered right AFTER it, with the same form values."""
from typing import Any, Callable, Optional

from ...logger import logger


class SubmitOnce:
    """``guard(action)`` runs ``action`` unless a press was already accepted.

    ``action`` returns True when NOTHING was sent and the user may correct the form and press again;
    anything else (an exception included: the broker may have received the order) keeps it shut."""

    def __init__(self) -> None:
        self._taken = False
        self.button: Optional[Any] = None

    def __call__(self, action: Callable[[], Any]) -> None:
        if self._taken:
            logger.info("Second press of an order button ignored: the first one was already taken")
            return
        self._taken = True
        if self.button is not None:
            self.button.disable()
        if action() is True:
            self._taken = False
            if self.button is not None:
                self.button.enable()
