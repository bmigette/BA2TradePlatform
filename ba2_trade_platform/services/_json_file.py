"""The atomic JSON write shared by the Overview heatmap's on-disk stores (``split_calendar_store``,
``reference_close_store``): a temp file next to the target, then ``os.replace``. ``os.replace`` onto a file another
process has open fails on Windows, so it is retried a few times. Whatever fails, no temp file is left behind."""
import json
import os
import threading
import time

from ..logger import logger

#: ``os.replace`` onto a file another process has open fails on Windows: retried this many times.
REPLACE_ATTEMPTS = 5


def write_atomically(path: str, doc, *, retry_s: float, what: str) -> None:
    """Write ``doc`` as JSON to ``path`` atomically. Raises ``OSError`` when the file cannot be written (the caller
    logs it and keeps its data in memory); ``what`` names the store in the warning about a temp file left behind."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    replaced = False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1)
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
                replaced = True
                break
            except PermissionError:
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(retry_s)
    finally:                                    # whatever failed (also a non-OSError from json.dump): no temp file left
        if not replaced:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning(f"{what}: could not remove the temp file {tmp} ({type(e).__name__}: {e})")


def sweep_stale_temp_files(folder: str, older_than_s: float, *, what: str) -> int:
    """Remove ``*.tmp`` files in ``folder`` last modified more than ``older_than_s`` ago (a crashed write's leftovers;
    a younger one may be another instance's write in progress). Returns how many were removed; failures are WARNINGs."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return 0
    except OSError as e:
        logger.warning(f"{what}: cannot list {folder} for stale temp files ({type(e).__name__}: {e})")
        return 0
    removed = 0
    cutoff = time.time() - older_than_s
    for name in names:
        if not name.endswith(".tmp"):
            continue
        path = os.path.join(folder, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning(f"{what}: could not remove the stale temp file {path} ({type(e).__name__}: {e})")
    if removed:
        logger.info(f"{what}: removed {removed} stale temp file{'s' if removed != 1 else ''} from {folder}")
    return removed
