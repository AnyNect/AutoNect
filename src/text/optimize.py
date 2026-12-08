"""Token optimizer cascade for command output.

Two complementary compressors, both verify-gated:

  1. local    -- deterministic ANSI strip + identical-line-run collapse
                 (src/text/compress). Wins on repetitive logs.
  2. headroom -- JSON-array crushing via headroom-ai SmartCrusher
                 (optional; lossless_only=True). Wins on JSON.

A candidate is accepted ONLY if verify() proves no hash / path / url /
version / number was lost. The smallest verified candidate wins; if
none is smaller than the input, the input is returned unchanged.
headroom is optional -- if it is not installed, or
AUTONECT_HEADROOM=0, the cascade degrades to the local optimizer.
"""
import logging
import os

from src.text.compress import compress as _local_compress, verify as _verify

logger = logging.getLogger(__name__)

MIN_BYTES = 512          # below this, compressing cannot help
_HR = None
_HR_TRIED = False


def _headroom():
    """Lazily build a lossless-only SmartCrusher, or None."""
    global _HR, _HR_TRIED
    if _HR_TRIED:
        return _HR
    _HR_TRIED = True
    if os.environ.get("AUTONECT_HEADROOM", "1") == "0":
        logger.info("headroom disabled by AUTONECT_HEADROOM=0")
        return None
    os.environ.setdefault("HEADROOM_OFFLINE", "1")  # no network, ever
    try:
        import headroom
        _HR = headroom.SmartCrusher(lossless_only=True)
        logger.info("headroom optimizer available (lossless_only=True)")
    except Exception as e:  # not installed, or import error
        logger.info("headroom not available (%s); local optimizer only", e)
        _HR = None
    return _HR


def _headroom_candidate(text):
    sc = _headroom()
    if sc is None:
        return None
    try:
        res = sc.crush(text, lossless_only=True)
        out = getattr(res, "compressed", None)
        if not isinstance(out, str) or not out:
            return None
        return out
    except Exception as e:
        logger.debug("headroom crush failed: %s", e)
        return None


def optimize_output(text: str, min_bytes: int = MIN_BYTES) -> str:
    """Return the smallest verify-safe compression of ``text``."""
    if not text or len(text) < min_bytes:
        return text

    candidates = [text]

    try:
        local = _local_compress(text)
        if _verify(text, local) == []:
            candidates.append(local)
    except Exception:
        pass

    hr = _headroom_candidate(text)
    if hr is not None and _verify(text, hr) == []:
        candidates.append(hr)

    best = min(candidates, key=len)
    if best is not text and len(best) < len(text):
        logger.info(
            "optimize_output: %d -> %d bytes (%d%% saved)",
            len(text), len(best),
            round(100 * (1 - len(best) / len(text))),
        )
    return best
