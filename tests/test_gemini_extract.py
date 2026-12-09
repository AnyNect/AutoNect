"""Fast (no-browser) tests for the Gemini markdown builder.

Guards the 2026-12-09 code-extraction fix: verbatim code must survive
markdownify as a real fence with preserved indentation, and skill
languages (command/attach/...) must keep their fence so
server._extract_response still finds them.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.ai.providers.gemini import _build_markdown, _fence_for


def test_python_block_preserves_indentation():
    md = _build_markdown("<p>GEMINICODEPH0</p>",
                         [{"idx": 0, "lang": "python",
                           "code": "def f():\n    x = 1\n    return x"}])
    assert "```python" in md
    assert "    x = 1" in md
    assert "GEMINICODEPH" not in md


def test_skill_lang_keeps_command_fence():
    md = _build_markdown("<p>GEMINICODEPH0</p>",
                         [{"idx": 0, "lang": "command",
                           "code": "echo hi\n    echo there"}])
    assert "```command" in md
    assert "    echo there" in md


def test_no_lang_still_fences():
    md = _build_markdown("<p>GEMINICODEPH0</p>",
                         [{"idx": 0, "lang": "", "code": "plain\n    indented"}])
    assert "```\n" in md
    assert "    indented" in md


def test_fence_widens_for_inner_backticks():
    md = _build_markdown("<p>GEMINICODEPH0</p>",
                         [{"idx": 0, "lang": "md", "code": "a ``` b"}])
    assert "````" in md


def test_placeholder_leak_cleaned():
    # A placeholder with no matching block must not survive.
    md = _build_markdown("<p>x GEMINICODEPH9 y</p>", [])
    assert "GEMINICODEPH" not in md


def test_fence_for():
    assert _fence_for("no backticks") == "```"
    assert _fence_for("a ``` b") == "````"
    assert _fence_for("````") == "`````"
