"""Regression tests for the 2026-12-16 add_message guards.

- truly blank rows are never stored
- consecutive duplicate assistant replies are skipped (keep the first)
- distinct assistant replies and all user messages are stored normally
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import src.database as db


def _init(tmp_path):
    db.DB_PATH = tmp_path / "t.db"
    c = db.get_db(); c.close()


def _count():
    c = db.get_db()
    n = c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    c.close()
    return n


def test_blank_skipped(tmp_path):
    _init(tmp_path)
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "assistant", "")
    assert _count() == 0


def test_consecutive_dup_assistant_skipped(tmp_path):
    _init(tmp_path)
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "assistant", "the same answer")
    db.add_message("c1", "assistant", "the same answer")
    db.add_message("c1", "assistant", "the same answer")
    assert _count() == 1


def test_distinct_assistant_kept(tmp_path):
    _init(tmp_path)
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "assistant", "first")
    db.add_message("c1", "assistant", "second")
    assert _count() == 2


def test_user_not_deduped(tmp_path):
    _init(tmp_path)
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "user", "same")
    db.add_message("c1", "user", "same")
    assert _count() == 2


def test_same_answer_after_user_turn_is_kept(tmp_path):
    """A repeat separated by a user turn is legitimate, not a retry."""
    _init(tmp_path)
    db.upsert_chat("c1", name="t")
    db.add_message("c1", "assistant", "the same answer")
    db.add_message("c1", "user", "do it again")
    db.add_message("c1", "assistant", "the same answer")
    assert _count() == 3
