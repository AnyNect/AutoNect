"""Regression tests for the 2026-12-16 token-reduction work.

- non-consecutive repeated lines are kept (compress must not lose code)
- context files are head-capped so Load Context stays small
- output thresholds are tighter
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.text.compress import compress, verify


def test_nonconsecutive_repeats_are_kept():
    line = "    connection = database.connect(settings.url)"
    src = "\n".join(["def load_user(i):", line, "def load_chat(i):", line])
    assert compress(src) == src


def test_verified_tokens_survive():
    src = "\n".join([
        "commit deadbeefdeadbeef " * 1 + "/src/main.py:42 v1.2.3",
        "other line",
        "commit deadbeefdeadbeef " * 1 + "/src/main.py:42 v1.2.3",
    ])
    out = compress(src)
    assert verify(src, out) == []


def test_context_head_limits_cover_all_large_files():
    from src.web import server
    for rel in ("personal/quran_progress.md", "FOR_AI.md"):
        assert rel in server.CONTEXT_HEAD_LIMIT, rel
        assert server.CONTEXT_HEAD_LIMIT[rel] <= 10_000


def test_output_thresholds_tightened():
    from src.web import server
    assert server.FILE_ATTACH_THRESHOLD <= 4 * 1024
    assert server.OUTPUT_FILE_THRESHOLD <= 25 * 1024
    from src.text.output_limit import OUTPUT_LIMIT
    assert OUTPUT_LIMIT <= 6 * 1024


def test_chat_usage_exposes_context_chars(tmp_path):
    import src.database as db
    db.DB_PATH = tmp_path / "t.db"
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "user", "x" * 1000)
    db.add_message("c1", "assistant", "y" * 500)
    u = db.get_chat_usage("c1")
    assert u["context_chars"] == 1500, u
