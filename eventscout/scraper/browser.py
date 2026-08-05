"""Playwright browser manager for scraping JS-heavy sites."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

from eventscout.config import settings

logger = logging.getLogger(__name__)


class BrowserManager:
    """Manages Playwright browser instances with context reuse.

    Usage:
        async with BrowserManager() as manager:
            async with manager.page() as page:
                await page.goto("https://example.com")
                html = await page.content()
    """

    def __init__(
        self,
        headless: bool | None = None,
        timeout_ms: int | None = None,
    ):
        """Initialize browser manager.

        Args:
            headless: Run browser in headless mode. Defaults to settings.browser_headless.
            timeout_ms: Default timeout for operations. Defaults to settings.browser_timeout_ms.
        """
        self.headless = headless if headless is not None else settings.browser_headless
        self.timeout_ms = timeout_ms or settings.browser_timeout_ms
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    async def __aenter__(self) -> "BrowserManager":
        """Start the browser."""
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Stop the browser."""
        await self.stop()

    async def start(self) -> None:
        """Start the Playwright browser."""
        if self._browser is not None:
            return

        logger.info(f"Starting browser (headless={self.headless})")
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
        )

        # Create a shared context with common settings
        self._context = await self._browser.new_context(
            viewport={"width": 1280, "height": 720},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        )
        self._context.set_default_timeout(self.timeout_ms)

    async def stop(self) -> None:
        """Stop the browser and clean up resources."""
        if self._context:
            await self._context.close()
            self._context = None

        if self._browser:
            await self._browser.close()
            self._browser = None

        if self._playwright:
            await self._playwright.stop()
            self._playwright = None

        logger.info("Browser stopped")

    @asynccontextmanager
    async def page(self) -> AsyncIterator[Page]:
        """Get a new page in the shared context.

        Yields:
            Playwright Page object.
        """
        if not self._context:
            raise RuntimeError("Browser not started. Use 'async with BrowserManager()'")

        page = await self._context.new_page()
        try:
            yield page
        finally:
            await page.close()

    async def fetch_page(
        self,
        url: str,
        wait_for: str | None = None,
        wait_for_timeout_ms: int = 5000,
    ) -> str:
        """Fetch a page and return its HTML content.

        Args:
            url: URL to fetch.
            wait_for: Optional selector to wait for before returning content.
            wait_for_timeout_ms: Timeout for wait_for selector.

        Returns:
            HTML content of the page.
        """
        async with self.page() as page:
            logger.debug(f"Fetching {url}")
            await page.goto(url, wait_until="domcontentloaded")

            if wait_for:
                try:
                    await page.wait_for_selector(wait_for, timeout=wait_for_timeout_ms)
                except Exception as e:
                    logger.warning(f"Timeout waiting for {wait_for}: {e}")

            return await page.content()

    async def fetch_with_scroll(
        self,
        url: str,
        scroll_count: int = 3,
        scroll_delay_ms: int = 1000,
    ) -> str:
        """Fetch a page with infinite scroll handling.

        Args:
            url: URL to fetch.
            scroll_count: Number of times to scroll down.
            scroll_delay_ms: Delay between scrolls.

        Returns:
            HTML content after scrolling.
        """
        async with self.page() as page:
            logger.debug(f"Fetching with scroll: {url}")
            await page.goto(url, wait_until="domcontentloaded")

            for i in range(scroll_count):
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(scroll_delay_ms / 1000)
                logger.debug(f"Scroll {i + 1}/{scroll_count}")

            return await page.content()


# Convenience function for simple fetches
async def fetch_html(url: str, requires_js: bool = False) -> str:
    """Fetch HTML from a URL.

    Args:
        url: URL to fetch.
        requires_js: If True, use Playwright. Otherwise, use httpx.

    Returns:
        HTML content.
    """
    if requires_js:
        async with BrowserManager() as browser:
            return await browser.fetch_page(url)
    else:
        import httpx

        async with httpx.AsyncClient(
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            },
            follow_redirects=True,
            timeout=30.0,
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.text
