import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.text.compress import compress, verify


def _opt(txt):
    """Mirror server._opt_field: keep original if verify loses anything."""
    c = compress(txt)
    if verify(txt, c):
        return txt
    return c


def test_collapses_repetitive_log():
    line = "Downloading chunk from https://cdn.example.com/x (sha 9f2a1c8b4e6d0a3f)"
    noisy = "\n".join([line] * 300 + ["ERROR in /src/main.py:42", "exit 1"])
    out = _opt(noisy)
    assert len(out) < len(noisy) / 10
    assert "ERROR in /src/main.py:42" in out
    assert "9f2a1c8b4e6d0a3f" in out


def test_never_loses_hashes_paths_versions():
    src = "\n".join([
        "built /a/b.py at v1.2.3",
        "commit deadbeefdeadbeef",
        "GET https://example.com/api",
    ] * 50)
    out = _opt(src)
    assert verify(src, out) == []


def test_small_text_not_expanded():
    # compress() may drop a trailing newline (splitlines/rejoin);
    # the contract is: never EXPANDED, content survives.
    src = "ok\n"
    out = _opt(src)
    assert out.strip() == "ok"
    assert len(out) <= len(src)
