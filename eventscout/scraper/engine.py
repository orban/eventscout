"""Scheduled multi-source collection and canonical ingestion."""

import argparse
import asyncio
import importlib
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from weakref import WeakKeyDictionary

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from eventscout.config import load_sources, settings
from eventscout.database import Database, Source
from eventscout.projection import project
from eventscout.scraper.browser import BrowserManager, fetch_html
from eventscout.scraper.parsers.base import BaseParser, SourceConfig

logger = logging.getLogger(__name__)

# One projection writer at a time: scheduler jobs interleave at await points, so two
# sources finishing together must not each project from the other's half-written state.
# Keyed by loop because a process may run several event loops over its life and an
# asyncio.Lock refuses to be shared across them.
_projection_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def projection_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _projection_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _projection_locks[loop] = lock
    return lock


@dataclass
class ScrapeResult:
    fetched_pages: int = 0
    parsed: int = 0
    observed: int = 0
    projected: int = 0
    rejected: int = 0
    error: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def build_source_config(key: str, raw: dict) -> SourceConfig:
    return SourceConfig(
        key=key,
        name=raw.get("name", key),
        url=raw.get("url", ""),
        parser=raw.get("parser", key),
        priority=int(raw.get("priority", 0)),
        schedule=raw.get("schedule", "0 */2 * * *"),
        requires_js=raw.get("requires_js", False),
        enabled=raw.get("enabled", True),
        extra=raw.get("extra", {}),
    )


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
    def __init__(self, db: Database | None = None, sources_path: Path | None = None):
        self.db = db or Database()
        self.sources_path = sources_path
        self.scheduler = AsyncIOScheduler()
        self.parsers: dict[str, BaseParser] = {}
        # Every yaml source, disabled ones included: the projection reads membership
        # from this registry, and a disabled source has to look retired, not absent.
        self.source_configs: dict[str, SourceConfig] = {}
        self._browser: BrowserManager | None = None

    async def start(self) -> None:
        logger.info("Starting scraper engine")
        self.source_configs = {
            key: build_source_config(key, raw)
            for key, raw in load_sources(self.sources_path, include_disabled=True).items()
        }
        for config in self.source_configs.values():
            if config.enabled:
                self._register_source(config)
        await self._rebuild_projection()
        self.scheduler.start()
        logger.info("Scheduler started with %d sources", len(self.parsers))

    async def stop(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        if self._browser:
            await self._browser.stop()
            self._browser = None

    async def _rebuild_projection(self) -> None:
        """Repair on boot, so a crash mid-transaction or a projection fix heals itself."""
        if not self.source_configs:
            logger.warning("No sources loaded; skipping startup projection rebuild")
            return
        if self._all_enabled_sources_stale():
            logger.warning(
                "all sources stale — serving existing projection until next successful scrape"
            )
            return
        async with projection_lock():
            events = self.db.rebuild_projection(self.source_configs.values())
        logger.info("Startup rebuild projected %d events", events)

    def _all_enabled_sources_stale(self) -> bool:
        """True only once every enabled source has a *recorded* last_success_at older
        than the TTL. A source that has never recorded a success (NULL) counts as fresh,
        matching the projection's own staleness rule, so a fresh database always rebuilds.

        Without this, an app down longer than stale_after_days would come back to a
        rebuild that excludes every observation as stale and deletes all events, rather
        than leaving the last-known-good projection in place until a source recovers.
        """
        enabled_keys = {key for key, config in self.source_configs.items() if config.enabled}
        if not enabled_keys:
            return False
        stale_cutoff = datetime.now() - timedelta(days=settings.stale_after_days)
        sources_by_key = {source.key: source for source in self.db.get_all_sources()}
        for key in enabled_keys:
            source = sources_by_key.get(key)
            if source is None or source.last_success_at is None:
                return False
            if source.last_success_at >= stale_cutoff:
                return False
        return True

    def _register_source(self, config: SourceConfig) -> None:
        """A source that cannot be registered is skipped; the others still start."""
        try:
            parser = self._load_parser(config)
            if not parser:
                logger.error("No parser found for %s", config.key)
                return
            trigger = CronTrigger.from_crontab(config.schedule)
            self.db.get_or_create_source(config.key, config.name, config.priority)
            self.scheduler.add_job(
                self._run_scraper,
                trigger=trigger,
                args=[config.key],
                id=f"scrape_{config.key}",
                replace_existing=True,
            )
            # Registered last: an unschedulable source must not be scrapeable either.
            self.parsers[config.key] = parser
        except Exception:
            logger.exception("Skipping source with unusable config: %s", config.key)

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

    def _check_guards(self, config: SourceConfig, source: Source, parsed: int) -> None:
        """Fail the run before it writes anything when the yield looks like a site change.

        The drop-ratio floor only applies once a successful run has set a baseline, so a
        source's first scrape is judged by `minimum_expected_events` alone.
        """
        minimum = int(config.extra.get("minimum_expected_events", 1))
        if parsed < minimum:
            raise RuntimeError(f"parser returned {parsed} events; minimum is {minimum}")
        baseline = source.events_found or 0
        if source.last_success_at and baseline and parsed * 2 < baseline:
            raise RuntimeError(
                f"parser returned {parsed} events; last successful run found {baseline}"
            )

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
            self._check_guards(parser.config, source, result.parsed)

            async with projection_lock():
                now = datetime.now()
                with self.db.connection(immediate=True) as conn:
                    result.observed = self.db.replace_source_observations(
                        conn, source.id, list(observations.values()), now=now
                    )
                    # Written before the projection so a source recovering from a stale
                    # spell counts as fresh in the run that revived it, not the next one.
                    self.db.record_source_run(
                        conn, source.id, success=True, events_found=result.parsed, now=now
                    )
                    result.projected = project(conn, self.source_configs.values(), now)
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
