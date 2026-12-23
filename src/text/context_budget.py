from pathlib import Path

NOTICE_CHARS = 100_000
URGE_CHARS = 150_000
LIMIT_CHARS = 200_000

def budget_level(chars: int) -> str:
    if chars >= LIMIT_CHARS:
        return "limit"
    if chars >= URGE_CHARS:
        return "urge"
    if chars >= NOTICE_CHARS:
        return "notice"
    return "ok"

def context_notice_line(chars: int) -> str | None:
    level = budget_level(chars)
    k = chars // 1000
    limit_k = LIMIT_CHARS // 1000
    if level == "notice":
        return f"[CONTEXT {k}k/{limit_k}k] Plan a handoff. Choose a natural stopping point."
    if level == "urge":
        return f"[CONTEXT {k}k/{limit_k}k] Finish the current small step, save progress, then hand off."
    if level == "limit":
        return f"[CONTEXT {k}k/{limit_k}k] Do not start new work. Save progress and hand off now."
    return None

def extra_text_files_chars(paths: list[str] | None) -> int:
    total = 0
    for p in paths or []:
        path = Path(p)
        if path.is_file():
            try:
                total += len(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
    return total
