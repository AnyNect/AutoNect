"""Regression tests for the 2026-12-16 token-reduction work.

- non-consecutive repeated long lines are collapsed (compress)
- context files are head-capped so Load Context stays small
- output thresholds are tighter
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.text.compress import compress, collapse_repeated_lines, verify


def test_nonconsecutive_repeat_kept():
    line = "cd /home/zizouurl/Desktop/AutoNect && grep -rn foo src/ --include=*.py"
    src = "\n".join(["a", line, "b", line, "c", line, "d"])
    out = compress(src)
    assert out.count(line) == 3, out
    assert verify(src, out) == []

def test_two_functions_keep_repeated_db_connect_line():
    db_line = "    connection = database.connect(settings.url)  # keep every occurrence"
    src = "\n".join([
        "def first_handler(database, settings):",
        db_line,
        "    return 1",
        "def second_handler(database, settings):",
        db_line,
        "    return 2",
    ])
    out = compress(src)
    assert out.count(db_line) == 2, out
    assert verify(src, out) == []


def test_short_lines_not_deduped():
    src = "\n".join(["a", "b", "a", "b", "a", "b"])
    out = collapse_repeated_lines(src)
    assert out == src


def test_verified_tokens_survive():
    src = "\n".join([
        "commit deadbeefdeadbeef " * 1 + "/src/main.py:42 v1.2.3",
        "other line",
        "commit deadbeefdeadbeef " * 1 + "/src/main.py:42 v1.2.3",
    ])
    out = compress(src)
    assert verify(src, out) == []


def test_context_head_limits_removed():
    """2026-12-30 decision: read-order files attach WHOLE.

    Head slices cut the files the AI needs at session start, which cost
    more in re-read commands than it saved in tokens.  The budget path
    (_plan_context, 140k) does any slicing it needs; the legacy per-file
    head limit stays empty.
    """
    from src.web import server
    assert server.CONTEXT_HEAD_LIMIT == {}


def test_output_thresholds_tightened():
    from src.web import server
    assert server.FILE_ATTACH_THRESHOLD <= 4 * 1024
    assert server.OUTPUT_FILE_THRESHOLD <= 25 * 1024
    assert server.PER_COMMAND_TAIL_BYTES <= 4 * 1024


def test_chat_usage_exposes_context_chars(tmp_path):
    import src.database as db
    db.DB_PATH = tmp_path / "t.db"
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "user", "x" * 1000)
    db.add_message("c1", "assistant", "y" * 500)
    u = db.get_chat_usage("c1")
    assert u["context_chars"] == 1500, u
