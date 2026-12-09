"""Fast tests for token estimation + cost math."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))
from datetime import datetime, timezone
from src.text.pricing import usage_for, estimate_tokens, cost_usd, _is_deepseek_peak


def test_estimate_tokens_ratios():
    assert estimate_tokens("a" * 100, "deepseek") == 30     # 0.3/char
    assert estimate_tokens("a" * 100, "gemini") == 25       # 0.25/char
    assert estimate_tokens("", "deepseek") == 0


def test_output_includes_thinking():
    u = usage_for("hi", "ans", "think", "deepseek")
    assert u["tokens_output"] == u["tokens_thinking"] + estimate_tokens("ans", "deepseek")


def test_deepseek_peak_window():
    off = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)   # Wed 12:00 -> off
    peak = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)   # Wed 02:00 -> peak
    assert _is_deepseek_peak(off) is False
    assert _is_deepseek_peak(peak) is True
    sat = datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc)   # Sat -> off
    assert _is_deepseek_peak(sat) is False


def test_gemini_cost_flat():
    # 1M in + 1M out = 0.30 + 2.50 = 2.80
    assert abs(cost_usd(1_000_000, 1_000_000, "gemini") - 2.80) < 1e-6


def test_deepseek_cost_offpeak_vs_peak():
    off = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    peak = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc)
    # 1M in + 1M out off-peak = 0.15 + 0.60 = 0.75
    assert abs(cost_usd(1_000_000, 1_000_000, "deepseek", off) - 0.75) < 1e-6
    # peak = 0.30 + 1.20 = 1.50
    assert abs(cost_usd(1_000_000, 1_000_000, "deepseek", peak) - 1.50) < 1e-6
