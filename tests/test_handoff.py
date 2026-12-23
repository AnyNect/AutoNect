"""Output cap, context engine and automatic handoff, with a fake provider."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import database
from src.parser.commands import extract_commands
from src.text import context_budget as budget
from src.text.output_limit import cap_fields


def test_short_output_is_untouched(tmp_path):
    assert cap_fields(["a" * 100, ""], directory=tmp_path) == ["a" * 100, ""]


def test_long_output_keeps_start_end_and_full_copy(tmp_path):
    text = "START\n" + "x\n" * 20_000 + "END"
    out, err = cap_fields([text, "short error"], directory=tmp_path)
    assert out.startswith("START") and out.endswith("END")
    assert "cut:" in out and len(out) < 6500
    assert err == "short error"
    assert [p.read_text() for p in tmp_path.glob("*.txt")] == [text]


def test_levels():
    assert [budget.level(n) for n in (99_999, 100_000, 150_000, 200_000)] == [
        "ok", "notice", "urge", "limit"]
    assert budget.context_line(10) == ""
    assert "only a handoff" in budget.context_line(210_000, ignored=True)


def test_handoff_fence_is_a_skill_and_prose_is_not():
    [cmd] = extract_commands("```handoff\nGoal: x\n```")
    assert cmd["skill"] == "handoff"
    assert extract_commands("Use a <handoff> block later.") == []


class FakePage:
    url = "https://chat.deepseek.com/a/chat/s/new"

    def __init__(self):
        self.visited, self.uploads = [], []

    def goto(self, url, **kw):
        self.visited.append(url)

    def wait_for_selector(self, *a, **kw):
        pass

    def set_input_files(self, selector, paths):
        self.uploads.append([Path(p).read_text() for p in paths])


class FakeProvider:
    selectors = {}

    def __init__(self):
        self.page, self.sent, self.fail = FakePage(), [], False

    def send_prompt(self, prompt):
        if self.fail:
            raise RuntimeError("send failed")
        self.sent.append(prompt)

    def get_response(self):
        return {"thinking": "", "answer": "ok", "commands": []}


@pytest.fixture
def app(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.web import server

    fake = FakeProvider()

    async def _ensure(name):
        return None

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(server, "provider", fake)
    monkeypatch.setattr(server, "ensure_provider", _ensure)
    monkeypatch.setattr(server, "_save_last_url", lambda: None)
    monkeypatch.setattr(server, "HANDOFF_DIR", tmp_path / "handoffs")
    database.upsert_chat("old", "https://chat.deepseek.com/a/chat/s/old", "Work")
    return TestClient(server.app), fake, server


def _replies(chat, n):
    for i in range(n):
        database.add_message(chat, "assistant", f"reply {i}")


def test_large_feedback_is_attached_cut_and_not_typed(app):
    client, fake, _ = app
    r = client.post("/api/ai-feedback", json={
        "command": "seq", "stdout": "\n".join(map(str, range(9000))),
        "exit_code": 0, "chat_id": "old"})
    assert r.status_code == 200
    assert "attached as a file" in fake.sent[-1] and len(fake.sent[-1]) < 1000
    [[attached]] = fake.page.uploads
    assert "cut:" in attached and len(attached) < 7000


def test_small_feedback_stays_inline(app):
    client, fake, _ = app
    client.post("/api/ai-feedback", json={
        "command": "pwd", "stdout": "/tmp", "exit_code": 0, "chat_id": "old"})
    assert "/tmp" in fake.sent[-1] and fake.page.uploads == []


def test_context_line_appears_when_chat_is_large(app):
    client, fake, _ = app
    database.record_context("old", "command_output", "x" * 160_000)
    client.post("/api/chat", json={"prompt": "hi", "session_id": "old"})
    assert "[CONTEXT 160k/200k]" in fake.sent[-1]


def test_early_handoff_is_refused_then_allowed(app):
    client, fake, _ = app
    body = {"chat_id": "old", "payload": "Goal: finish"}
    assert client.post("/api/handoff", json=body).json()["switched"] is False
    _replies("old", 6)
    data = client.post("/api/handoff", json=body).json()
    assert data["switched"] and data["parent_id"] == "old"
    assert fake.page.visited == ["https://chat.deepseek.com/"]
    assert "Goal: finish" in fake.sent[-1]
    assert database.handoff_parent(data["session_id"]) == "old"
    assert database.get_chat("old")


def test_chain_limit_without_user_messages(app):
    client, _, _ = app
    chat = "old"
    database.add_message(chat, "user", "go")
    results = []
    for _ in range(4):
        _replies(chat, 6)
        data = client.post("/api/handoff",
                           json={"chat_id": chat, "payload": "n"}).json()
        results.append(data["switched"])
        chat = data.get("session_id", chat)
    assert results == [True, True, True, False]


def test_failed_switch_keeps_notes_and_returns(app):
    client, fake, server = app
    _replies("old", 6)
    fake.fail = True
    r = client.post("/api/handoff", json={"chat_id": "old", "payload": "keep me"})
    assert r.status_code == 500
    assert (server.HANDOFF_DIR / "old.md").read_text() == "keep me"
    assert fake.page.visited[-1].endswith("/old")
    assert len(database.get_chat_list()) == 1
