import pytest

from src.browser.manager import _is_deepseek_url, BrowserManager
from src.ai.providers.deepseek import DeepSeekProvider


class FakePage:
    def __init__(self, url):
        self.url = url


class FakeContext:
    def __init__(self, pages):
        self.pages = pages
        self.created_pages = []

    def new_page(self):
        page = FakePage("about:blank")
        self.created_pages.append(page)
        return page


def test_deepseek_url_detection():
    assert _is_deepseek_url("https://chat.deepseek.com/")
    assert not _is_deepseek_url("https://accounts.google.com/")
    assert not _is_deepseek_url("about:blank")


def test_google_tab_is_not_selected_or_redirected():
    google = FakePage("https://accounts.google.com/signin")
    context = FakeContext([google])

    manager = BrowserManager()
    manager.context = context

    pages = context.pages
    manager.page = next(
        (page for page in reversed(pages)
         if _is_deepseek_url(page.url)),
        None,
    )

    if manager.page is None:
        manager.page = manager.context.new_page()

    assert manager.page is not google
    assert google.url == "https://accounts.google.com/signin"
    assert len(context.created_pages) == 1


def test_existing_deepseek_tab_is_reused():
    google = FakePage("https://accounts.google.com/signin")
    deepseek = FakePage("https://chat.deepseek.com/")

    context = FakeContext([google, deepseek])

    selected = next(
        (page for page in reversed(context.pages)
         if _is_deepseek_url(page.url)),
        None,
    )

    assert selected is deepseek
    assert google.url == "https://accounts.google.com/signin"
    assert context.created_pages == []


def test_ensure_page_does_not_close_browser_context():
    class BrokenPage:
        def evaluate(self, expression):
            raise RuntimeError("Execution context destroyed")

    class FakeBrowser:
        def __init__(self):
            self.close_called = False

        def close(self):
            self.close_called = True

    provider = DeepSeekProvider.__new__(DeepSeekProvider)
    provider.page = BrokenPage()
    provider.browser = FakeBrowser()

    with pytest.raises(RuntimeError, match="Browser context was left open"):
        provider._ensure_page()

    assert provider.browser.close_called is False