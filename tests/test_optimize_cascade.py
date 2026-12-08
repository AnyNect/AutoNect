import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.text.optimize import optimize_output
from src.text.compress import verify


def test_repetitive_log_crushed():
    line = "Downloading chunk https://cdn.example.com/x sha 9f2a1c8b4e6d0a3f"
    noisy = "\n".join([line] * 300 + ["ERROR /src/main.py:42", "exit 1"])
    out = optimize_output(noisy)
    assert len(out) < len(noisy) / 10
    assert "ERROR /src/main.py:42" in out
    assert verify(noisy, out) == []


def test_json_array_compressed():
    import pytest
    from src.text import optimize as _optmod
    if _optmod._headroom() is None:
        pytest.skip('headroom not installed; JSON path degrades to local')
    js = '{"items":[' + ','.join('{"id":%d,"name":"item%d","ok":true}' % (i, i) for i in range(200)) + ']}'
    out = optimize_output(js)
    assert len(out) < len(js)
    assert verify(js, out) == []


def test_small_text_untouched():
    assert optimize_output("ok\n") == "ok\n"


def test_never_loses_tokens():
    src = "\n".join(["built /a/b.py at v1.2.3", "commit deadbeefdeadbeef"] * 60)
    out = optimize_output(src)
    assert verify(src, out) == []
