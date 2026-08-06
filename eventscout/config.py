"""Configuration settings for EventScout."""

import logging
from pathlib import Path
from typing import Literal

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from environment and .env file."""

    model_config = SettingsConfigDict(
        env_prefix="EVENTSCOUT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    db_name: str = "eventscout.db"

    # Web server
    host: str = "127.0.0.1"
    port: int = 8000
    debug: bool = False

    # Scraper settings
    scrape_interval_minutes: int = 60
    browser_headless: bool = True
    browser_timeout_ms: int = 30000
    max_concurrent_scrapers: int = 2

    # Event retention
    stale_after_days: int = 7
    delete_after_days: int = 30

    # Logging
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @property
    def base_dir(self) -> Path:
        """Base directory of the project."""
        return Path(__file__).parent.parent

    @property
    def data_dir(self) -> Path:
        """Directory for data files."""
        return self.base_dir / "data"

    @property
    def sources_file(self) -> Path:
        """Path to sources.yaml configuration."""
        return self.base_dir / "sources.yaml"

    @property
    def db_path(self) -> Path:
        """Full path to the SQLite database."""
        return self.data_dir / self.db_name

    @property
    def templates_dir(self) -> Path:
        """Path to Jinja2 templates."""
        return Path(__file__).parent / "web" / "templates"

    @property
    def static_dir(self) -> Path:
        """Path to static files."""
        return Path(__file__).parent / "static"


# Global settings instance
settings = Settings()


def load_sources(sources_path: Path | None = None, *, include_disabled: bool = False) -> dict:
    """Load source configurations from sources.yaml, keyed by source ID.

    Each config carries a `priority` trust rank: explicit in yaml, else file position,
    numbered across every source so disabling one does not renumber the rest. Scrapers
    want the enabled sources; the projection wants the whole registry with its `enabled`
    flags, since a disabled source is retired deliberately rather than merely absent.
    """
    sources_path = sources_path or settings.sources_file
    if not sources_path.exists():
        logger.warning(f"Sources file not found: {sources_path}")
        return {}

    with open(sources_path) as f:
        data = yaml.safe_load(f)

    sources = data.get("sources", {})

    loaded = {}
    for rank, (name, config) in enumerate(sources.items(), start=1):
        enabled = bool(config.get("enabled", True))
        if not enabled and not include_disabled:
            continue
        loaded[name] = {
            **config,
            "priority": int(config.get("priority", rank)),
            "enabled": enabled,
        }

    logger.info(f"Loaded {len(loaded)} sources from {sources_path}")
    return loaded
