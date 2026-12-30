"""Compact, unique references for commands echoed back to the AI.

The command text was already in the AI's own message.  Echoing the full
text inside every command-output block repeats it in context -- on a
long session that is the single biggest avoidable echo.  We replace it
with a short content-hash reference plus a one-line preview:

  - the hash is unique per distinct command (same text -> same ref,
    different text -> different ref), so two blocks cannot be confused;
  - the preview keeps the block readable in a log;
  - the preview is length-bounded, so a heredoc cannot be re-sent.
"""
import hashlib
import re

PREVIEW_CHARS = 60


def command_ref(command: str) -> str:
    """Unique short reference for the FULL command text."""
    digest = hashlib.sha1((command or "").encode("utf-8", "surrogatepass"))
    return "cmd:" + digest.hexdigest()[:10]


def command_preview(command: str, limit: int = PREVIEW_CHARS) -> str:
    """First non-empty line, whitespace collapsed, bounded to `limit`."""
    line = ""
    for raw in (command or "").splitlines():
        if raw.strip():
            line = re.sub(r"\s+", " ", raw.strip())
            break
    if len(line) <= limit:
        return line
    return line[: limit - 1].rstrip() + "\u2026"


def command_label(command: str, preview: bool = True) -> str:
    """`cmd:<hash>  <preview>` -- the form that goes back into context."""
    ref = command_ref(command)
    if not preview or not (command or "").strip():
        return ref
    return f"{ref}  {command_preview(command)}"
