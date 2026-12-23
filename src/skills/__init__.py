from pathlib import Path
"""Skill dispatch for non-command skills (attach, kaggle, queue, ...).

'command' is handled by the server's PTY path and never reaches here,
except when it carries the queue prefix: the parser strips the prefix
and sets queued: True, and the dispatcher routes that entry to the
server-side background runner (queue_runner) instead of the PTY.
"""
from typing import Callable, Dict

from src.skills import attach as _attach
from src.skills import queue_runner as _queue_runner
from src.skills import kaggle as _kaggle
from src.skills import research as _research

Handler = Callable[[str, dict], dict]

HANDLERS: Dict[str, Handler] = {
    "attach": _attach.handle,
    "kaggle": _kaggle.handle,
    "research": _research.handle,
}


def get_handler(skill: str):
    return HANDLERS.get(skill)


__all__ = ["HANDLERS", "get_handler", "queue_runner"]


HANDOFF_DIR = Path("data/handoffs")
MAX_HANDOFF_CHARS = 3000

def handle_handoff(payload: str, ctx: dict | None = None) -> dict:
    text = (payload or "").strip()
    if len(text) > MAX_HANDOFF_CHARS:
        text = text[:MAX_HANDOFF_CHARS]
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    chat_id = (ctx or {}).get("chat_id") or "default"
    out_path = (HANDOFF_DIR / f"{chat_id}.md").resolve()
    out_path.write_text(text, encoding="utf-8")
    return {"status": "ok", "path": str(out_path), "chars": len(text)}

HANDLERS["handoff"] = handle_handoff
