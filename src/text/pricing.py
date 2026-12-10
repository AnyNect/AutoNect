"""Token estimation + API-equivalent cost for AutoNect providers.

AutoNect drives the FREE web apps (DeepSeek free plan, Gemini free tier).
To show what a conversation WOULD cost if billed at API rates, we estimate
tokens from text and multiply by the provider's published per-token price.

Token estimate is a heuristic (char count * provider ratio):
  DeepSeek docs: 1 English char ~= 0.3 token   -> 0.3 tokens/char
  Gemini rule of thumb: ~4 chars/token          -> 0.25 tokens/char
These are ESTIMATES; the API's own counter is the only exact source.

Prices verified 2026-12-09 via live research (USD per 1,000,000 tokens):
  DeepSeek V4.1-Flash  input 0.15 off-peak / 0.30 peak (cache miss)
                       output 0.60 off-peak / 1.20 peak
                       peak = 01:00-04:00 & 06:00-10:00 UTC, Mon-Fri
  Gemini 3.5 Flash-Lite input 0.30, output 2.50 (output includes thinking)
"""
from datetime import datetime, timezone

PRICING = {
    "deepseek": {
        "label": "DeepSeek",
        "model": "deepseek-v4.1-flash",
        "chars_to_tokens": 0.3,
        "input_offpeak": 0.15, "input_peak": 0.30,
        "output_offpeak": 0.60, "output_peak": 1.20,
    },
    "gemini": {
        "label": "Gemini",
        "model": "gemini-3.5-flash-lite",
        "chars_to_tokens": 0.25,
        "input": 0.30, "output": 2.50,
    },
}


def _is_deepseek_peak(now=None):
    """DeepSeek peak = 01-04 and 06-10 UTC on weekdays."""
    now = now or datetime.now(timezone.utc)
    if now.weekday() >= 5:          # Sat/Sun -> off-peak all day
        return False
    return (1 <= now.hour < 4) or (6 <= now.hour < 10)


def estimate_tokens(text, provider="deepseek"):
    if not text:
        return 0
    ratio = PRICING.get(provider, PRICING["deepseek"])["chars_to_tokens"]
    return int(round(len(text) * ratio))


def cost_usd(tokens_input, tokens_output, provider="deepseek", now=None):
    p = PRICING.get(provider, PRICING["deepseek"])
    if provider == "gemini":
        return tokens_input / 1e6 * p["input"] + tokens_output / 1e6 * p["output"]
    peak = _is_deepseek_peak(now)
    ip = p["input_peak"] if peak else p["input_offpeak"]
    op = p["output_peak"] if peak else p["output_offpeak"]
    return tokens_input / 1e6 * ip + tokens_output / 1e6 * op


def usage_for(prompt_text, answer_text, thinking_text="", provider="deepseek",
              now=None, prior_chars=0):
    """Return token counts + estimated cost for one exchange.

    The API bills the WHOLE conversation on every turn, so tokens_input
    is the cumulative context, not one message. prior_chars is the total
    character length of every message already in the chat (user text,
    command outputs, file attachments, prior replies). Without it a long
    session is under-billed by orders of magnitude (2026-12-10).

    Prior *thinking* is NOT re-sent: DeepSeek web sends no `tools`
    parameter, so reasoning_content from earlier turns is not
    concatenated (DEEPSEEK.md). Current-turn thinking still counts as
    OUTPUT, and is included in tokens_output below.

    tokens_thinking is the thinking subset, for display only.
    """
    provider = (provider or "deepseek").lower()
    ratio = PRICING.get(provider, PRICING["deepseek"])["chars_to_tokens"]
    ti = int(round((prior_chars + len(prompt_text or "")) * ratio))
    th = estimate_tokens(thinking_text, provider)
    ans = estimate_tokens(answer_text, provider)
    to = ans + th
    meta = PRICING.get(provider, PRICING["deepseek"])
    return {
        "tokens_input": ti,
        "tokens_output": to,
        "tokens_thinking": th,
        "cost_usd": round(cost_usd(ti, to, provider, now), 6),
        "model": meta["model"],
        "provider": provider,
        "peak": _is_deepseek_peak(now) if provider == "deepseek" else None,
    }
