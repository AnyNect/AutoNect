"""Gemini provider -- browser automation via the signed-in Google profile.

Mirrors DeepSeekProvider's interface (connect / send_prompt /
get_response) so the server swaps providers without caring which is
active. Selectors were harvested from a live signed-in page on
2026-12-08. Two Gemini-specific constraints:

  * The prompt box is a contenteditable (.ql-editor), NOT a textarea,
    so it is filled with keyboard.insert_text, not page.fill.
  * The page never reaches networkidle (long-lived connections), so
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
    "textarea": "rich-textarea .ql-editor",
    "send_button": "gem-icon-button.send-button.has-input",
    "stop_button": "gem-icon-button.send-button.stop",
    "assistant_container": "message-content",
    "thinking_block": "model-thoughts",
    "code_block": "code-block",
    "conversation": ".conversation-container",
    "file_input": "input[type='file']",
    "title_suffix": " - Gemini",
}
try:
    SELECTORS = {**_FALLBACK, **json.loads(SELECTORS_FILE.read_text())}
    logger.debug("Loaded Gemini selectors from %s", SELECTORS_FILE)
except Exception as e:
    logger.warning("Gemini selectors file unusable (%s); using built-in", e)
    SELECTORS = dict(_FALLBACK)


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

        # Editor must be present before we call this connected.
        self.page.wait_for_selector(self.selectors["textarea"],
                                    state="attached", timeout=45000)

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

    def _wait_until_processing(self, timeout_ms=15000):
        deadline = time.time() + timeout_ms / 1000.0
        while time.time() < deadline:
            if self._is_processing():
                return True
            time.sleep(0.3)
        return False

    def _wait_for_response(self):
        deadline = time.time() + self.response_timeout / 1000.0
        while time.time() < deadline:
            if not self._is_processing():
                count = self.page.evaluate(
                    "() => document.querySelectorAll(%r).length"
                    % self.selectors["assistant_container"]
                )
                if count > self._msg_before:
                    return
            time.sleep(1.0)
        raise TimeoutError("Timed out waiting for Gemini to finish")

    # ── send ─────────────────────────────────────────────────────

    def send_prompt(self, prompt, max_send_attempts=3):
        self._ensure_page()
        try:
            self._msg_before = self.page.evaluate(
                "() => document.querySelectorAll(%r).length"
                % self.selectors["assistant_container"]
            )
        except Exception:
            self._msg_before = 0

        editor = self.selectors["textarea"]
        send_btn = self.selectors["send_button"]

        for attempt in range(1, max_send_attempts + 1):
            try:
                self.page.wait_for_selector(editor, state="visible", timeout=15000)
                # Gemini's editor is contenteditable: clear it, then type.
                self.page.click(editor)
                self.page.keyboard.press("Control+A")
                self.page.keyboard.press("Backspace")
                self.page.keyboard.insert_text(prompt)
                time.sleep(0.4)
                # The send button renders only once the box has input, and
                # on a cold SPA load it can lag for several seconds. Enter
                # submits in the default Gemini config, so try the button
                # briefly and fall back to Enter rather than burning a 10s
                # timeout on every cold send.
                try:
                    self.page.wait_for_selector(send_btn, state="attached", timeout=3000)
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

    def get_response(self):
        self._wait_for_response()
        logger.info("Extracting Gemini response...")

        thinking = self.page.evaluate(f"""
            () => {{
                const b = document.querySelectorAll('{self.selectors["thinking_block"]}');
                return b.length ? b[b.length - 1].innerText.trim() : '';
            }}
        """)

        html = self.page.evaluate(f"""
            () => {{
                const c = document.querySelectorAll('{self.selectors["assistant_container"]}');
                if (!c.length) return '';
                return c[c.length - 1].innerHTML;
            }}
        """)

        markdown = md(html or "") if html else ""
        markdown = re.sub(r'\n{3,}', '\n\n', markdown).strip()
        logger.info("Gemini extraction complete (%d chars)", len(markdown))
        # Code fences survive markdownify, so skill extraction happens
        # in server._extract_response via extract_commands(answer).
        return {"thinking": thinking, "answer": markdown, "commands": []}

    def close(self):
        logger.info("Closing Gemini provider...")
        self.browser.close()
        logger.info("Gemini provider closed")
