"""Scheduled multi-source collection and canonical ingestion."""

import argparse
import asyncio
import importlib
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from eventscout.config import load_sources
from eventscout.database import Database
from eventscout.scraper.browser import BrowserManager, fetch_html
from eventscout.scraper.parsers.base import BaseParser, SourceConfig

logger = logging.getLogger(__name__)


@dataclass
class ScrapeResult:
    fetched_pages: int = 0
    parsed: int = 0
    created: int = 0
    merged: int = 0
    updated: int = 0
    rejected: int = 0
    error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def build_source_urls(config: SourceConfig, reference_time: datetime | None = None) -> list[str]:
    """Expand a source URL template into a bounded, ordered fetch list."""
    reference_time = reference_time or datetime.now()
    days_ahead = max(1, int(config.extra.get("days_ahead", 1)))
    date_format = config.extra.get("date_format", "%Y/%m/%d")
    urls = []
    if "{date}" in config.url:
        urls.extend(
            config.url.format(date=(reference_time + timedelta(days=offset)).strftime(date_format))
            for offset in range(days_ahead)
        )
    else:
        urls.append(config.url)
    urls.extend(config.extra.get("urls", []))
    return list(dict.fromkeys(url for url in urls if url))


class ScraperEngine:
    def __init__(self, db: Database | None = None):
        self.db = db or Database()
        self.scheduler = AsyncIOScheduler()
        self.parsers: dict[str, BaseParser] = {}
        self._browser: BrowserManager | None = None

    async def start(self) -> None:
        logger.info("Starting scraper engine")
        for source_id, config in load_sources().items():
            self._register_source(source_id, config)
        self.scheduler.start()
        logger.info("Scheduler started with %d sources", len(self.parsers))

    async def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        if self._browser:
            await self._browser.stop()
            self._browser = None

    def _register_source(self, source_id: str, raw: dict) -> None:
        config = SourceConfig(
            key=source_id,
            name=raw.get("name", source_id),
            url=raw.get("url", ""),
            parser=raw.get("parser", source_id),
            priority=int(raw.get("priority", 0)),
            schedule=raw.get("schedule", "0 */2 * * *"),
            requires_js=raw.get("requires_js", False),
            enabled=raw.get("enabled", True),
            extra=raw.get("extra", {}),
        )
        parser = self._load_parser(config)
        if not parser:
            logger.error("No parser found for %s", source_id)
            return
        self.parsers[source_id] = parser
        self.db.get_or_create_source(config.key, config.name, config.priority)
        self.scheduler.add_job(
            self._run_scraper,
            trigger=CronTrigger.from_crontab(config.schedule),
            args=[source_id],
            id=f"scrape_{source_id}",
            replace_existing=True,
        )

    def _load_parser(self, config: SourceConfig) -> BaseParser | None:
        try:
            module = importlib.import_module(f"eventscout.scraper.parsers.{config.parser}")
        except ImportError:
            logger.exception("Parser module not found: %s", config.parser)
            return None
        class_name = f"{config.parser.title().replace('_', '')}Parser"
        parser_class = getattr(module, class_name, None)
        if parser_class and issubclass(parser_class, BaseParser):
            return parser_class(config)
        for attribute in vars(module).values():
            if (
                isinstance(attribute, type)
                and issubclass(attribute, BaseParser)
                and attribute is not BaseParser
            ):
                return attribute(config)
        return None

    async def _get_browser(self) -> BrowserManager:
        if not self._browser:
            self._browser = BrowserManager()
            await self._browser.start()
        return self._browser

    async def _fetch(self, parser: BaseParser, url: str) -> str:
        if parser.config.requires_js:
            browser = await self._get_browser()
            wait_for = parser.config.extra.get("wait_for")
            return await browser.fetch_page(url, wait_for=wait_for)
        return await fetch_html(url)

    async def _run_scraper(self, source_id: str) -> ScrapeResult:
        parser = self.parsers.get(source_id)
        result = ScrapeResult()
        if not parser:
            result.error = f"unknown source: {source_id}"
            return result

        source = self.db.get_or_create_source(
            parser.config.key, parser.config.name, parser.config.priority
        )
        reference_time = datetime.now()
        try:
            observations = {}
            for url in build_source_urls(parser.config, reference_time):
                html = await self._fetch(parser, url)
                result.fetched_pages += 1
                events = await parser.parse_events(
                    html=html,
                    source_url=url,
                    reference_time=reference_time,
                )
                for event in events:
                    event = parser.normalize_event(event)
                    if not event.title or not event.start_time or not event.url:
                        result.rejected += 1
                        continue
                    event.source_id = source.id
                    if not event.source_event_id:
                        event.source_event_id = parser.generate_event_id(
                            event.url, event.start_time.isoformat()
                        )
                    observations[event.source_event_id] = event

            result.parsed = len(observations)
            minimum = int(parser.config.extra.get("minimum_expected_events", 1))
            if result.parsed < minimum:
                raise RuntimeError(f"parser returned {result.parsed} events; minimum is {minimum}")

            self.db.mark_source_events_stale(source.id)
            for event in observations.values():
                upsert = self.db.upsert_event_with_result(event)
                setattr(result, upsert.status, getattr(result, upsert.status) + 1)
            self.db.update_source_stats(source.id, success=True, events_found=result.parsed)
            logger.info("Completed %s: %s", source_id, result.as_dict())
        except Exception as exc:
            logger.exception("Scrape failed for %s", source_id)
            result.error = str(exc)
            self.db.update_source_stats(source.id, success=False, events_found=result.parsed)
        return result

    async def run_once(self, source_id: str | None = None) -> dict[str, dict]:
        if source_id:
            if source_id not in self.parsers:
                return {source_id: ScrapeResult(error=f"unknown source: {source_id}").as_dict()}
            return {source_id: (await self._run_scraper(source_id)).as_dict()}
        results = {}
        for item in self.parsers:
            results[item] = (await self._run_scraper(item)).as_dict()
        return results


async def run_engine_cli() -> None:
    parser = argparse.ArgumentParser(description="EventScout scraper engine")
    parser.add_argument("--source")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)
    engine = ScraperEngine()
    try:
        await engine.start()
        if args.once:
            print(await engine.run_once(args.source))
            return
        while True:
            await asyncio.sleep(60)
    finally:
        await engine.stop()


if __name__ == "__main__":
    asyncio.run(run_engine_cli())
