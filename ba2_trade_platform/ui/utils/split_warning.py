"""The owner may trade a symbol whose stock split is not settled; the page says that the app's share count may be the old one."""
from nicegui import ui


def warn_undecided_split(account_id: int, symbol: str) -> None:
    from ...core.split_day import open_question
    question = open_question(account_id, symbol)
    if question:
        ui.notify(f"CAREFUL: {question}. Check the share count at the broker", type='warning', timeout=20000, multi_line=True,
                  close_button=True, classes='break-words')
