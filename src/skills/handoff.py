"""handoff skill -- the AI asks to continue in a new chat.

Nothing happens here: the frontend waits for pending commands to finish
and then calls /api/handoff, which does the switch.
"""


def handle(payload: str, ctx: dict) -> dict:
    return {"chars": len(payload)}
