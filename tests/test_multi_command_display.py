"""Multi-command feedback must NOT claim the commands were piped.

HAZARD 4 (2026-10-07): several command blocks in one AI turn are run
SEPARATELY by the frontend (one card at a time over /ws/execute).  The
file-attach feedback header joined them with " | ", so the AI was told
`Command: A | B | C` -- reading as a real shell pipe, which it was not.
Fixed to a " ; " join (still not a shell line, but honest about the
sequence).  This test pins the honest form and the per-command body.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.web.server import build_wrapped_commands_output
from src.text.command_ref import command_ref


def test_per_command_body_lists_each_separately():
    cmds = [
        {"command": "head -1 a.txt", "exit_code": 0, "stdout": "A\n", "stderr": ""},
        {"command": "cat b.txt", "exit_code": 0, "stdout": "B\n", "stderr": ""},
    ]
    out = build_wrapped_commands_output(cmds)
    # Two independent wrappers, one per command.
    assert out.count("[SYSTEM_COMMAND_OUTPUT]") == 2
    assert out.count("[/SYSTEM_COMMAND_OUTPUT]") == 2
    # 2026-12-30: the echo is a COMPACT, UNIQUE ref + bounded preview --
    # not the full command text (the AI already has it).
    assert f"Command: {command_ref('head -1 a.txt')}  head -1 a.txt" in out
    assert f"Command: {command_ref('cat b.txt')}  cat b.txt" in out
    # No pipe-join anywhere.
    assert " | " not in out


def test_full_command_text_not_echoed():
    """A long heredoc must not be re-sent inside the output block."""
    long_cmd = "cat > /tmp/x << 'EOF'\n" + "echo line\n" * 200 + "EOF\n"
    out = build_wrapped_commands_output(
        [{"command": long_cmd, "exit_code": 0, "stdout": "ok\n", "stderr": ""}])
    assert command_ref(long_cmd) in out
    assert "echo line\necho line" not in out
    assert len(out) < len(long_cmd) + 200


def test_distinct_commands_get_distinct_refs():
    a = command_ref("ls a")
    b = command_ref("ls b")
    assert a != b
    assert command_ref("ls a") == a

def test_no_pipe_join_in_server_source():
    """Guard: the command_display header must not re-introduce ' | '."""
    src = open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "src", "web", "server.py"), encoding="utf-8").read()
    assert '" | ".join' not in src, "command_display must not pipe-join"
