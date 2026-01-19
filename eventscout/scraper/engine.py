"""Scraper engine with APScheduler-based job scheduling."""

import argparse
import asyncio
import importlib
import logging
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from eventscout.config import load_sources, settings
from eventscout.database import Database, Event
from eventscout.scraper.browser import BrowserManager, fetch_html
from eventscout.scraper.parsers.base import BaseParser, SourceConfig

logger = logging.getLogger(__name__)


class ScraperEngine:
    """Manages scraping jobs and executes parsers."""

    def __init__(self, db: Database | None = None):
        """Initialize the scraper engine.

        Args:
            db: Database instance. Creates new one if not provided.
        """
        self.db = db or Database()
        self.scheduler = AsyncIOScheduler()
        self.parsers: dict[str, BaseParser] = {}
        self._browser: BrowserManager | None = None

    async def start(self) -> None:
        """Start the scraper engine and scheduler."""
        logger.info("Starting scraper engine")

        # Load and register sources
        sources = load_sources()
        for source_id, config in sources.items():
            self._register_source(source_id, config)

        # Start scheduler
        self.scheduler.start()
        logger.info(f"Scheduler started with {len(self.parsers)} sources")

    async def stop(self) -> None:
        """Stop the scraper engine."""
        logger.info("Stopping scraper engine")
        self.scheduler.shutdown(wait=False)

        if self._browser:
            await self._browser.stop()
            self._browser = None

    def _register_source(self, source_id: str, config: dict) -> None:
        """Register a source with its parser and schedule."""
        try:
            # Create SourceConfig
            source_config = SourceConfig(
                name=config.get("name", source_id),
                url=config.get("url", ""),
                parser=config.get("parser", source_id),
                schedule=config.get("schedule", "0 */2 * * *"),
                requires_js=config.get("requires_js", False),
                enabled=config.get("enabled", True),
                extra=config.get("extra", {}),
            )

            # Load parser class
            parser = self._load_parser(source_config)
            if not parser:
                logger.warning(f"Could not load parser for {source_id}")
                return

            self.parsers[source_id] = parser

            # Ensure source exists in database
            self.db.get_or_create_source(source_config.name)

            # Schedule the scraping job
            trigger = CronTrigger.from_crontab(source_config.schedule)
            self.scheduler.add_job(
                self._run_scraper,
                trigger=trigger,
                args=[source_id],
                id=f"scrape_{source_id}",
                replace_existing=True,
            )

            logger.info(f"Registered source: {source_id} (schedule: {source_config.schedule})")

        except Exception as e:
            logger.error(f"Failed to register source {source_id}: {e}")

    def _load_parser(self, config: SourceConfig) -> BaseParser | None:
        """Load parser class by name."""
        parser_name = config.parser

        # Try to import from parsers module
        try:
            module = importlib.import_module(
                f"eventscout.scraper.parsers.{parser_name}"
            )
            # Convention: parser class is named {Name}Parser
            class_name = f"{parser_name.title().replace('_', '')}Parser"
            parser_class = getattr(module, class_name, None)

            if parser_class and issubclass(parser_class, BaseParser):
                return parser_class(config)

            # Try alternative class naming
            for attr_name in dir(module):
                attr = getattr(module, attr_name)
                if (
                    isinstance(attr, type)
                    and issubclass(attr, BaseParser)
                    and attr is not BaseParser
                ):
                    return attr(config)

        except ImportError as e:
            logger.debug(f"Parser module not found: {parser_name} ({e})")
        except Exception as e:
            logger.error(f"Error loading parser {parser_name}: {e}")

        return None

    async def _get_browser(self) -> BrowserManager:
        """Get or create browser instance."""
        if not self._browser:
            self._browser = BrowserManager()
            await self._browser.start()
        return self._browser

    async def _run_scraper(self, source_id: str) -> int:
        """Run a single scraper and store results.

        Args:
            source_id: ID of the source to scrape.

        Returns:
            Number of events found.
        """
        parser = self.parsers.get(source_id)
        if not parser:
            logger.error(f"No parser found for {source_id}")
            return 0

        logger.info(f"Starting scrape: {source_id}")
        start_time = datetime.now()

        try:
            # Fetch content
            if parser.config.requires_js:
                browser = await self._get_browser()
                html = await browser.fetch_page(parser.config.url)
            else:
                html = await fetch_html(parser.config.url, requires_js=False)

            # Parse events
            events = await parser.parse_events(html=html)

            # Get source from database
            source = self.db.get_or_create_source(parser.config.name)

            # Normalize and store events
            count = 0
            for event in events:
                event = parser.normalize_event(event)
                event.source_id = source.id
                self.db.upsert_event(event)
                count += 1

            # Update source stats
            self.db.update_source_stats(source.id, success=True, events_found=count)

            elapsed = (datetime.now() - start_time).total_seconds()
            logger.info(f"Completed scrape: {source_id} - {count} events in {elapsed:.1f}s")

            return count

        except Exception as e:
            logger.error(f"Scrape failed for {source_id}: {e}")

            # Update source stats with failure
            source = self.db.get_or_create_source(parser.config.name)
            self.db.update_source_stats(source.id, success=False, events_found=0)

            return 0

    async def run_once(self, source_id: str | None = None) -> dict[str, int]:
        """Run scrapers once (for testing or manual runs).

        Args:
            source_id: Specific source to run, or None for all.

        Returns:
            Dictionary of source_id -> event count.
        """
        results = {}

        if source_id:
            if source_id in self.parsers:
                results[source_id] = await self._run_scraper(source_id)
            else:
                logger.error(f"Unknown source: {source_id}")
        else:
            for sid in self.parsers:
                results[sid] = await self._run_scraper(sid)

        return results


async def run_engine_cli():
    """CLI entry point for scraper engine."""
    parser = argparse.ArgumentParser(description="EventScout Scraper Engine")
    parser.add_argument(
        "--source",
        "-s",
        help="Specific source to scrape",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run once and exit (don't schedule)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    # Configure logging
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    engine = ScraperEngine()

    try:
        await engine.start()

        if args.once:
            results = await engine.run_once(args.source)
            print(f"Results: {results}")
        else:
            # Run forever
            logger.info("Scraper engine running. Press Ctrl+C to stop.")
            while True:
                await asyncio.sleep(60)

    except KeyboardInterrupt:
        logger.info("Received interrupt signal")
    finally:
        await engine.stop()


if __name__ == "__main__":
    asyncio.run(run_engine_cli())
