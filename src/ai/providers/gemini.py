"""Gemini provider -- browser automation via the signed-in Google profile.

Mirrors DeepSeekProvider's interface (connect / send_prompt /
get_response) so the server swaps providers without caring which is
active.

Selectors were re-harvested from a live signed-in page on 2026-12-09
after the 2026-12-08 set proved to be DeepSeek's element names pasted
in (rich-textarea, message-content, model-thoughts -- none exist on
Gemini). The real Gemini DOM is class-obfuscated, so extraction keys
off stable data-test-id anchors:

  * composer : [contenteditable="true"]        (was rich-textarea .ql-editor)
  * send     : button[aria-label="Send message"]  (was gem-icon-button...)
  * user turn: section[data-test-id="user-query"]
  * AI turn  : section[data-test-id="model-response"], which carries
               data-turn-status="streaming" -> "settled". That attribute
               is the completion signal (probed: streaming t=1,
               settled t=13) -- no stop-button polling needed.

The page never reaches networkidle (long-lived connections), so
connect() waits on domcontentloaded + the editor selector.
"""
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from markdownify import markdownify as md

from src.ai.provider import AIProvider
from src.browser.manager import BrowserManager
from src.browser.observer import DOMObserver
from src.core.config import config

logger = logging.getLogger(__name__)

SELECTORS_FILE = Path(__file__).parent / "gemini_selectors.json"
_FALLBACK = {
    "base_url": "https://gemini.google.com/app",
    "editor": "[contenteditable=\"true\"]",
    "prompt_input": "div[data-test-id=\"prompt-input\"] [contenteditable=\"true\"]",
    "send_button": "button[aria-label=\"Send message\"]",
    "stop_button": "button[aria-label*=\"Stop\" i]",
    "user_query": "section[data-test-id=\"user-query\"]",
    "model_response": "section[data-test-id=\"model-response\"]",
    "response_status_attr": "data-turn-status",
    "status_settled": "settled",
    "signed_in": "a[aria-label*=\"Google Account\" i], a[href*=\"accounts.google.com\"]",
    "title_suffix": " - Gemini",
}
try:
    SELECTORS = {**_FALLBACK, **json.loads(SELECTORS_FILE.read_text())}
    logger.debug("Loaded Gemini selectors from %s", SELECTORS_FILE)
except Exception as e:
    logger.warning("Gemini selectors file unusable (%s); using built-in", e)
    SELECTORS = dict(_FALLBACK)


# ── structured extraction (mirrors DeepSeek: verbatim <pre>, placeholders) ──
# Gemini renders code as plain <pre> whose textContent preserves whitespace,
# with a language label (span) a few ancestors up. markdownify over raw HTML
# collapses <pre> whitespace, so code MUST be captured verbatim first, swapped
# for a placeholder, then re-inserted as a real fenced block. Skill languages
# (command, attach, ...) keep their bare fence so server._extract_response can
# find and run them.
_EXTRACT_JS = r"""
(() => {
  const SEL = __SEL__;
  const secs = document.querySelectorAll(SEL);
  if (!secs.length) return {html: '', blocks: []};
  const last = secs[secs.length - 1];
  const kids = last.querySelectorAll(':scope > div');
  const content = kids.length ? kids[0] : last;
  const clone = content.cloneNode(true);

  const LANG_RE = /^(python|py|javascript|js|typescript|ts|bash|shell|sh|zsh|command|queuecommand|attach|queueattach|kaggle|queuekaggle|research|queueresearch|json|html|css|xml|yaml|yml|sql|text|plaintext|c|cpp|c\+\+|java|go|rust|ruby|php|markdown|md|dockerfile|diff|console|output)$/i;
  function langFor(pre) {
    let e = pre;
    for (let k = 0; k < 6 && e; k++) {
      for (const x of e.querySelectorAll('*')) {
        if (x.children.length) continue;
        const t = (x.textContent || '').trim();
        if (t && t.length <= 16 && LANG_RE.test(t)) return t.toLowerCase();
      }
      e = e.parentElement;
    }
    return '';
  }

  const livePres = [...content.querySelectorAll('pre')];
  const clonePres = [...clone.querySelectorAll('pre')];
  const blocks = [];
  clonePres.forEach((pre, i) => {
    let code = (livePres[i] ? livePres[i].textContent : pre.textContent) || '';
    if (code.endsWith('\n')) code = code.slice(0, -1);  // drop the single trailing newline
    blocks.push({ idx: i, code: code, lang: livePres[i] ? langFor(livePres[i]) : '' });
    pre.parentNode.replaceChild(
      document.createTextNode('\n\nGEMINICODEPH' + i + '\n\n'), pre);
  });

  // Strip only toolbar chrome from the NON-code remainder. Do NOT strip
  // [aria-label] broadly -- that can delete the code wrapper.
  clone.querySelectorAll('button, gem-icon, mat-icon').forEach(e => e.remove());
  return { html: clone.innerHTML, blocks: blocks };
})()
"""

_SKILL_LANGS = {
    "command", "queuecommand", "attach", "queueattach",
    "kaggle", "queuekaggle", "research", "queueresearch",
}


def _fence_for(text: str) -> str:
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


def _build_markdown(html: str, blocks) -> str:
    """markdownify the prose, then splice verbatim code back as fences."""
    markdown = md(html or "", heading_style="ATX") if html else ""
    markdown = re.sub(r'\n*Copy\n*', '\n', markdown)
    markdown = re.sub(r'\n*Download\n*', '\n', markdown)
    for b in blocks or []:
        ph = "GEMINICODEPH%d" % b["idx"]
        code = b.get("code", "") or ""
        lang = (b.get("lang") or "").strip()
        fence = _fence_for(code)
        if lang in _SKILL_LANGS:
            block = "\n\n%s%s\n%s\n%s\n\n" % (fence, lang, code, fence)
        elif lang:
            block = "\n\n%s%s\n%s\n%s\n\n" % (fence, lang, code, fence)
        else:
            block = "\n\n%s\n%s\n%s\n\n" % (fence, code, fence)
        markdown = markdown.replace(ph, block)
    markdown = re.sub(r'\s*GEMINICODEPH\d+\s*', '\n', markdown)
    markdown = re.sub(r'\n{3,}', '\n\n', markdown).strip()
    return markdown


class GeminiProvider(AIProvider):
    def __init__(self):
        self.browser = BrowserManager()
        self.page = None
        self.observer = None
        self.base_url = SELECTORS.get("base_url", "https://gemini.google.com/app")
        self.response_timeout = config.get("ai", "response_timeout_ms", default=180000)
        self.selectors = SELECTORS
        self._msg_before = 0

    # ── lifecycle ────────────────────────────────────────────────

    def connect(self):
        logger.info("Connecting to Gemini...")
        self.page = self.browser.launch()

        def hostname(url):
            try:
                return urlsplit(url).hostname
            except (TypeError, ValueError):
                return None

        provider_host = hostname(self.base_url)
        current = self.page.url
        # Never navigate a third-party page (e.g. the DeepSeek tab that
        # a previous provider left open). Open a separate Gemini tab.
        if current and current != "about:blank" and hostname(current) != provider_host:
            logger.warning(
                "Current page is not Gemini (%s); preserving it and "
                "creating a separate provider tab.", current,
            )
            self.page = self.browser.new_page()
            current = self.page.url

        if "gemini.google.com" not in (current or ""):
            last_err = None
            for attempt in range(1, 4):
                try:
                    # Gemini never reaches networkidle (long-lived
                    # connections), so wait on domcontentloaded only.
                    self.page.goto(self.base_url, timeout=45000,
                                   wait_until="domcontentloaded")
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    logger.warning("Gemini navigation attempt %d/3 failed: %s",
                                   attempt, e)
                    if attempt < 3:
                        time.sleep(2 * attempt)
            if last_err is not None:
                raise last_err

        # Editor must be present before we call this connected. The
        # composer is a contenteditable div; wait for it visible.
        self.page.wait_for_selector(self.selectors["editor"],
                                    state="visible", timeout=30000)

        try:
            signed_in = self.page.evaluate(
                "() => !!document.querySelector(%r)" % self.selectors["signed_in"]
            )
        except Exception:
            signed_in = False
        if not signed_in:
            raise RuntimeError(
                "Gemini is not signed in. Open the AutoNect browser, go to "
                "gemini.google.com and sign in, then reconnect."
            )

        # Grant clipboard perms so the "Copy response" button's output
        # can be read back directly -- Gemini's own rendered markdown,
        # more faithful than reconstructing from HTML.
        try:
            ctx = getattr(self.browser, "context", None)
            if ctx is not None:
                ctx.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin="https://gemini.google.com")
        except Exception as e:
            logger.debug("clipboard permission grant failed: %s", e)

        self.observer = DOMObserver(self.page)
        self.observer.start()
        logger.info("Gemini connected successfully")

    def _ensure_page(self):
        try:
            self.page.evaluate("1")
        except Exception as e:
            raise RuntimeError(
                "Gemini page is unavailable. Browser context was left "
                "open to preserve existing sessions and tabs."
            ) from e

    # ── generation state ─────────────────────────────────────────

    def _is_processing(self):
        try:
            return self.page.evaluate(
                "() => !!document.querySelector(%r)" % self.selectors["stop_button"]
            )
        except Exception:
            return False

    def _count_responses(self):
        return self.page.evaluate(
            "() => document.querySelectorAll(%r).length"
            % self.selectors["model_response"]
        )

    def _last_status(self):
        attr = self.selectors["response_status_attr"]
        return self.page.evaluate(
            """() => {
                const n = document.querySelectorAll(%r);
                if (!n.length) return null;
                return n[n.length - 1].getAttribute(%r);
            }""" % (self.selectors["model_response"], attr)
        )

    def _wait_for_response(self):
        settled = self.selectors["status_settled"]
        deadline = time.time() + self.response_timeout / 1000.0
        last_err = None
        i = 0
        while time.time() < deadline:
            i += 1
            try:
                count = self._count_responses()
                status = self._last_status() if count else None
                if count > self._msg_before and status == settled:
                    logger.info("Gemini settled (count=%d) after %ds", count, i)
                    return
                if i % 10 == 0:
                    logger.info("wait: count=%d status=%s before=%d",
                                count, status, self._msg_before)
            except Exception as e:
                last_err = e
                if i % 10 == 0:
                    logger.warning("wait eval error (count/status): %s", e)
            time.sleep(1.0)
        raise TimeoutError(
            "Timed out waiting for Gemini to finish (last_err=%r)" % (last_err,))

    # ── send ─────────────────────────────────────────────────────

    def send_prompt(self, prompt, max_send_attempts=3):
        self._ensure_page()
        try:
            self._msg_before = self._count_responses()
        except Exception:
            self._msg_before = 0

        editor = self.selectors["editor"]
        send_btn = self.selectors["send_button"]

        for attempt in range(1, max_send_attempts + 1):
            try:
                self.page.wait_for_selector(editor, state="visible", timeout=15000)
                # Contenteditable: clear, then type.
                self.page.click(editor)
                self.page.keyboard.press("Control+A")
                self.page.keyboard.press("Backspace")
                self.page.keyboard.insert_text(prompt)
                time.sleep(0.4)
                # The send button enables once the box has input. Click
                # it when visible; fall back to Enter rather than burning
                # a timeout on every cold send.
                try:
                    self.page.wait_for_selector(send_btn, state="visible", timeout=3000)
                    self.page.click(send_btn)
                    logger.info("Prompt sent to Gemini via button (attempt %d)", attempt)
                except Exception:
                    self.page.keyboard.press("Enter")
                    logger.info("Prompt sent to Gemini via Enter (attempt %d)", attempt)
                return
            except Exception as e:
                logger.warning("Gemini send attempt %d/%d failed: %s",
                               attempt, max_send_attempts, e)
                if attempt == max_send_attempts:
                    raise
                time.sleep(2 * attempt)

    # ── extract ──────────────────────────────────────────────────

    def _copy_last_response(self):
        """Copy the LAST response via Gemini's own "Copy response" button.

        Two details that bit us (2026-12-09):
          * target the LAST model-response section, not the richest one,
            and scope the button lookup to THAT section -- query_selector
            on the page returns the first copy button (an early reply);
          * the copy toolbar renders a beat AFTER the send/stop button
            disappears, so wait for the button to appear before clicking.
        Returns the copied markdown, or None to fall back to HTML.
        """
        try:
            try:
                self.page.evaluate("() => navigator.clipboard.writeText('')")
            except Exception:
                pass
            secs = self.page.query_selector_all(self.selectors["model_response"])
            if not secs:
                return None
            target = secs[-1]  # the newest reply
            target.scroll_into_view_if_needed(timeout=5000)

            # The toolbar (with Copy response) lags the settled state.
            # Poll for THIS section's button before touching the clipboard.
            btn = None
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    target.hover(timeout=3000)
                except Exception:
                    pass
                btn = target.query_selector('button[aria-label="Copy response"]')
                if btn is not None:
                    break
                time.sleep(0.5)
            if btn is None:
                return None

            try:
                btn.click(timeout=4000, force=True)
            except Exception:
                # JS click on the LAST copy button as a last resort.
                self.page.evaluate(
                    '() => { const s=[...document.querySelectorAll('
                    '\'section[data-test-id="model-response"]\')].pop(); '
                    'if (!s) return; const b=[...s.querySelectorAll('
                    '\'button[aria-label="Copy response"]\')].pop(); '
                    'if (b) b.click(); }')

            for _ in range(12):
                time.sleep(0.5)
                try:
                    txt = self.page.evaluate(
                        "async () => { try { return await navigator.clipboard.readText(); } "
                        "catch (e) { return ''; } }")
                except Exception:
                    txt = ""
                if txt and txt.strip():
                    return txt
            return None
        except Exception as e:
            logger.debug("copy-response path failed: %s", e)
            return None

    def get_response(self):
        self._wait_for_response()
        logger.info("Extracting Gemini response...")
        copied = self._copy_last_response()
        if copied:
            logger.info("Gemini extraction via copy button (%d chars)", len(copied))
            return {"thinking": "", "answer": copied.strip(), "commands": []}
        logger.info("copy button unavailable; falling back to HTML extraction")
        try:
            data = self.page.evaluate(
                _EXTRACT_JS.replace("__SEL__", json.dumps(self.selectors["model_response"])))
        except Exception as e:
            logger.warning("Gemini structured extract failed (%s); fallback", e)
            data = {"html": "", "blocks": []}
        html = (data or {}).get("html", "") or ""
        blocks = (data or {}).get("blocks", []) or []
        markdown = _build_markdown(html, blocks)
        logger.info("Gemini extraction complete (%d chars, %d code block(s))",
                    len(markdown), len(blocks))
        return {"thinking": "", "answer": markdown, "commands": []}

    def close(self):
        logger.info("Closing Gemini provider...")
        self.browser.close()
        logger.info("Gemini provider closed")
