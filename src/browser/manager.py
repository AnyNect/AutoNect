import logging
import os
import time
from urllib.parse import urlsplit
from patchright.sync_api import sync_playwright as patchright_playwright

from src.core.config import config

logger = logging.getLogger(__name__)


def _is_deepseek_url(url):
    try:
        hostname = urlsplit(url).hostname or ""
        return (
            hostname == "chat.deepseek.com"
            or hostname.endswith(".chat.deepseek.com")
        )
    except (TypeError, ValueError):
        return False


def _profile_dir():
    return (os.environ.get("AUTONECT_PROFILE")
            or config.get("browser", "profile_path"))


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def _clear_stale_singleton_lock(profile, logger=None):
    """Chromium leaves SingletonLock as a symlink to hostname-PID.

    If the owning PID is gone the lock is stale; unlink it so the next
    launch_persistent_context does not trip on it. Returns True if a
    stale lock was removed.
    """
    if not profile:
        return False
    lock = os.path.join(str(profile), "SingletonLock")
    try:
        if not os.path.islink(lock) and not os.path.exists(lock):
            return False
        target = os.readlink(lock) if os.path.islink(lock) else ""
        pid = None
        if "-" in target:
            tail = target.rsplit("-", 1)[-1]
            if tail.isdigit():
                pid = int(tail)
        if pid is not None and _pid_alive(pid):
            return False  # a live browser still owns it
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            try:
                os.unlink(os.path.join(str(profile), name))
            except FileNotFoundError:
                pass
        if logger:
            logger.info("Cleared stale profile lock (dead pid=%s)", pid)
        return True
    except Exception as e:
        if logger:
            logger.debug("stale lock check failed: %s", e)
        return False


def _goto_with_retry(page, url, attempts=4, logger=None):
    """Navigate, retrying on transient Chromium network errors.

    ERR_NETWORK_CHANGED fires when Docker recreates a veth/bridge
    interface mid-navigation. It is not a real connectivity failure,
    so a short backoff retry almost always succeeds.
    """
    transient = (
        "ERR_NETWORK_CHANGED", "ERR_NET_RESET", "ERR_CONNECTION_RESET",
        "ERR_CONNECTION_CLOSED", "ERR_TIMED_OUT", "ERR_ABORTED",
    )
    last = None
    for i in range(1, attempts + 1):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            return
        except Exception as e:
            last = e
            if not any(t in str(e) for t in transient):
                raise
            if logger:
                logger.warning("goto %s failed (attempt %d/%d): %s",
                               url, i, attempts, str(e).splitlines()[0])
            time.sleep(2 * i)
    raise last


class BrowserManager:

    def __init__(self):
        self.headless = config.get(
            "browser",
            "headless",
            default=False
        )

        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None

    def new_page(self):
        """Create a page without disturbing existing browser tabs."""
        if self.context is not None:
            self.page = self.context.new_page()
        elif self.browser is not None:
            self.page = self.browser.new_page()
        else:
            raise RuntimeError("Browser is not running")

        return self.page

    def launch(self):
        # Keep flags minimal so Google OAuth cross-origin iframes and
        # site isolation work normally, while Patchright handles CDP stealth.
        common_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--disable-setuid-sandbox",
        ]

        if self.headless:
            logger.info("Starting Patchright headless")
            self.playwright = patchright_playwright().start()
            self.browser = self.playwright.chromium.launch(
                headless=True,
                args=common_args
            )
            self.page = self.browser.new_page(
                viewport={"width": 1280, "height": 720},
                locale="en-US",
                timezone_id="America/New_York",
            )
        else:
            logger.info("Starting Thorium headed via Patchright")
            self.playwright = patchright_playwright().start()

            self.context = self.playwright.chromium.launch_persistent_context(
                user_data_dir=(
                    os.environ.get("AUTONECT_PROFILE")
                    or config.get("browser", "profile_path")
                ),
                executable_path=config.get(
                    "browser",
                    "thorium_path"
                ),
                headless=False,
                args=common_args,
                no_viewport=True,
            )

            existing_pages = self.context.pages

            # Reuse a DeepSeek tab, never an unrelated tab.
            self.page = next(
                (page for page in reversed(existing_pages)
                 if _is_deepseek_url(page.url)),
                None,
            )

            if self.page:
                logger.info("Reusing DeepSeek page: %s", self.page.url)
            else:
                self.page = self.context.new_page()
                logger.info(
                    "No DeepSeek page found; created a separate tab. "
                    "Existing tabs were left untouched."
                )

        logger.info("Browser ready")
        return self.page

    def close(self):
        logger.info("Closing browser resources...")
        if self.context:
            try:
                self.context.close()
                logger.debug("Browser context closed")
            except Exception as e:
                logger.warning("Context close error (ignored): %s", e)

        if self.browser:
            try:
                self.browser.close()
                logger.debug("Browser instance closed")
            except Exception as e:
                logger.warning("Browser close error (ignored): %s", e)

        if self.playwright:
            try:
                self.playwright.stop()
                logger.debug("Playwright stopped")
            except Exception as e:
                logger.warning("Playwright stop error (ignored): %s", e)

        # The profile lock is released asynchronously by the Chromium
        # process after the driver stops. An immediate relaunch on the
        # same profile (provider swap) otherwise dies with
        # "Connection closed while reading from the driver". Wait for
        # the lock to clear, bounded; clear it if its owner is dead.
        profile = _profile_dir()
        deadline = time.time() + 10
        while time.time() < deadline:
            if _clear_stale_singleton_lock(profile, logger):
                break
            lock = os.path.join(str(profile), "SingletonLock") if profile else ""
            if not lock or not os.path.exists(lock):
                break
            time.sleep(0.25)

        logger.info("Browser resources closed")
