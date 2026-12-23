"""Cap command output before it reaches the model.

Attaching a file keeps the DeepSeek page from lagging, but the model
still reads the whole file. Long output is therefore cut to its start
and end first, and the full text is saved to disk so the AI can search
it with grep -n / sed -n.
"""
import logging
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

OUTPUT_LIMIT = 6000            # characters kept, shared by all fields
HEAD_SHARE = 3500 / 5500       # start/end split of what is kept
KEPT_SHARE = 5500 / 6000       # the rest of the budget is for the notice
MAX_AGE_SECONDS = 7 * 24 * 3600
OUTPUT_DIR = Path("data/tmp/outputs")


def _cleanup(directory: Path) -> None:
    cutoff = time.time() - MAX_AGE_SECONDS
    for old in directory.glob("*.txt"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass


def _cut(text: str, budget: int, directory: Path) -> str:
    keep = int(budget * KEPT_SHARE)
    head = int(keep * HEAD_SHARE)
    tail = keep - head
    where = "it could not be saved"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _cleanup(directory)
        path = (directory / f"{uuid.uuid4().hex[:12]}.txt").resolve()
        path.write_text(text, encoding="utf-8", errors="replace")
        where = f"full output saved to {path} - use grep -n or sed -n on it"
    except OSError as e:
        logger.warning("could not save full output: %s", e)
    lines = text.count("\n") + 1
    notice = (f"\n...[cut: {len(text)} characters, {lines} lines in total; "
              f"{where}]...\n")
    return text[:head] + notice + (text[-tail:] if tail else "")


def cap_fields(fields: list, limit: int = OUTPUT_LIMIT,
               directory: Path = OUTPUT_DIR) -> list:
    """Return ``fields`` with their combined size held to about ``limit``.

    Short fields stay whole and their unused share goes to the long
    ones, so a short error message is never lost behind a long log.
    """
    fields = [f or "" for f in fields]
    if sum(len(f) for f in fields) <= limit:
        return fields
    out = list(fields)
    remaining = limit
    order = sorted(range(len(fields)), key=lambda i: len(fields[i]))
    for position, i in enumerate(order):
        share = remaining // (len(order) - position)
        if len(fields[i]) <= share:
            remaining -= len(fields[i])
            continue
        # A floor keeps every command readable in very large batches.
        budget = max(share, 400)
        out[i] = _cut(fields[i], budget, directory)
        remaining = max(0, remaining - budget)
    return out
