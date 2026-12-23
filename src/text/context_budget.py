"""Measure how full a chat is, and tell the AI when to hand off.

The AI cannot see its own context size, so the server measures it
(characters stored for the chat) and appends one short [CONTEXT] line
to outgoing messages. The AI decides when to hand off, with a
``handoff`` block.
"""
NOTICE = 100_000   # about 30k tokens
URGE = 150_000     # about 45k tokens
LIMIT = 200_000    # about 60k tokens

MIN_REPLIES = 5    # no early handoff in a brand-new chat
MAX_CHAIN = 3      # automatic handoffs allowed without a user message


def level(chars: int, notice: int = NOTICE, urge: int = URGE,
          limit: int = LIMIT) -> str:
    if chars >= limit:
        return "limit"
    if chars >= urge:
        return "urge"
    if chars >= notice:
        return "notice"
    return "ok"


def context_line(chars: int, ignored: bool = False, notice: int = NOTICE,
                 urge: int = URGE, limit: int = LIMIT) -> str:
    """The line to append to a message, or '' while the chat is small.

    ``ignored`` means the chat was already at the limit two replies ago.
    """
    current = level(chars, notice, urge, limit)
    if current == "ok":
        return ""
    size = f"[CONTEXT {chars // 1000}k/{limit // 1000}k]"
    if current == "notice":
        return f"{size} Plan a handoff. Choose a natural stopping point."
    if current == "urge":
        return (f"{size} Finish the current small step, save progress, "
                "then hand off.")
    if ignored:
        return f"{size} Reply with only a handoff block now. Run nothing else."
    return f"{size} Do not start new work. Save progress and hand off now."
