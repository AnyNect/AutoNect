"""Provider-per-chat lock: a chat stores its provider at creation and
keeps it; get_chat_provider is the server's source of truth."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import src.database as db


def _use_temp_db(tmp_path):
    db.DB_PATH = tmp_path / "test.db"


def test_provider_defaults_to_deepseek(tmp_path, monkeypatch):
    _use_temp_db(tmp_path)
    db.upsert_chat("c1", name="A")
    assert db.get_chat_provider("c1") == "deepseek"


def test_provider_persists_on_create(tmp_path):
    _use_temp_db(tmp_path)
    db.upsert_chat("c2", name="B", provider="gemini")
    assert db.get_chat_provider("c2") == "gemini"
    chat = db.get_chat("c2")
    assert chat["provider"] == "gemini"


def test_provider_is_not_rewritten_by_later_upsert(tmp_path):
    _use_temp_db(tmp_path)
    db.upsert_chat("c3", name="C", provider="gemini")
    # a later message-level upsert must not change the lock
    db.upsert_chat("c3", name="C-renamed")
    assert db.get_chat_provider("c3") == "gemini"


def test_chat_list_carries_provider(tmp_path):
    _use_temp_db(tmp_path)
    db.upsert_chat("c4", name="D", provider="gemini")
    rows = {r["id"]: r for r in db.get_chat_list()}
    assert rows["c4"]["provider"] == "gemini"


def test_unknown_chat_provider_falls_back(tmp_path):
    _use_temp_db(tmp_path)
    assert db.get_chat_provider("does-not-exist") == "deepseek"
