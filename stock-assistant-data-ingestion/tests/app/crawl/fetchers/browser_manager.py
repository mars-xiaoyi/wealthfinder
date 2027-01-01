from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.crawl.fetchers import browser_manager


@pytest.fixture
def playwright(monkeypatch) -> MagicMock:
    """The started playwright object async_playwright().start() returns; its
    chromium.launch() returns a browser whose new_context() returns a context."""
    started = MagicMock()
    started.stop = AsyncMock()
    browser = MagicMock()
    browser.close = AsyncMock()
    browser.new_context = AsyncMock(return_value=MagicMock())
    started.chromium.launch = AsyncMock(return_value=browser)
    factory = MagicMock()
    factory.return_value.start = AsyncMock(return_value=started)
    monkeypatch.setattr(browser_manager, "async_playwright", factory)
    return started


async def browser_manager_start_success(playwright):
    manager = browser_manager.BrowserManager()

    await manager.start()

    browser_manager.async_playwright.return_value.start.assert_awaited_once_with()
    playwright.chromium.launch.assert_awaited_once_with(
        channel="chromium",
        headless=True,
        args=["--disable-blink-features=AutomationControlled"],
    )


async def browser_manager_stop_success(playwright):
    """The browser is closed and then playwright stopped, each once, and the manager
    can no longer hand out contexts."""
    manager = browser_manager.BrowserManager()
    await manager.start()
    calls = MagicMock()
    calls.attach_mock(playwright.chromium.launch.return_value.close, "browser_close")
    calls.attach_mock(playwright.stop, "playwright_stop")

    await manager.stop()
    await manager.stop()

    assert calls.mock_calls == [mock.call.browser_close(), mock.call.playwright_stop()]
    calls.browser_close.assert_awaited_once_with()
    calls.playwright_stop.assert_awaited_once_with()
    with pytest.raises(RuntimeError):
        await manager.acquire_context()


async def browser_manager_stop_not_started(playwright):
    manager = browser_manager.BrowserManager()

    await manager.stop()

    browser_manager.async_playwright.assert_not_called()


async def browser_manager_acquire_context_success(playwright):
    manager = browser_manager.BrowserManager()
    await manager.start()
    browser = playwright.chromium.launch.return_value
    contexts = [MagicMock(), MagicMock()]
    browser.new_context.side_effect = contexts

    first = await manager.acquire_context()
    second = await manager.acquire_context()

    assert [first, second] == contexts
    assert (
        browser.new_context.await_args_list
        == [
            mock.call(
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
                ),
                locale="zh-HK",
                extra_http_headers={"Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8"},
            )
        ]
        * 2
    )


async def browser_manager_acquire_context_not_started():
    manager = browser_manager.BrowserManager()

    with pytest.raises(RuntimeError):
        await manager.acquire_context()


async def browser_manager_release_context_success():
    manager = browser_manager.BrowserManager()
    context = MagicMock()
    context.close = AsyncMock()

    await manager.release_context(context)

    context.close.assert_awaited_once_with()
