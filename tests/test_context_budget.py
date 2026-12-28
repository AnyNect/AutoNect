"""Regression tests for the context-budget notice (wired 2026-12-28)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.text.context_budget import (budget_level, context_notice_line,
                                     extra_text_files_chars)


def test_levels():
    assert budget_level(0) == "ok"
    assert budget_level(99_999) == "ok"
    assert budget_level(100_000) == "notice"
    assert budget_level(149_999) == "notice"
    assert budget_level(150_000) == "urge"
    assert budget_level(199_999) == "urge"
    assert budget_level(200_000) == "limit"


def test_notice_lines():
    assert context_notice_line(50_000) is None
    assert "handoff" in context_notice_line(100_000)
    assert "Finish the current small step" in context_notice_line(150_000)
    assert "Do not start new work" in context_notice_line(200_000)
    assert "[CONTEXT 100k/200k]" in context_notice_line(100_000)


def test_extra_text_files_chars(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x" * 500)
    assert extra_text_files_chars([str(f), str(tmp_path / "missing")]) == 500
    assert extra_text_files_chars(None) == 0


def test_server_wires_the_budget_module():
    """The notice function must actually be imported by the server."""
    from src.web import server
    assert callable(getattr(server, "context_notice_line", None))
    assert callable(getattr(server, "extra_text_files_chars", None))
