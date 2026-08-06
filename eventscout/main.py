"""EventScout main entry point.

Runs the FastAPI web server with optional background scraping.
"""

import argparse
import asyncio
import json
import logging
import signal
import sys
from typing import NoReturn

import uvicorn

from eventscout.config import settings


def setup_logging(debug: bool = False) -> None:
    """Configure logging."""
    level = logging.DEBUG if debug else getattr(logging, settings.log_level)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


async def run_with_scraper(host: str, port: int, debug: bool) -> NoReturn:
    """Run web server with background scraper."""
    from eventscout.scraper.engine import ScraperEngine
    from eventscout.web.app import app

    # Set up scraper
    engine = ScraperEngine()
    await engine.start()

    # Store engine reference for graceful shutdown
    app.state.scraper_engine = engine

    # Configure uvicorn
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="debug" if debug else "info",
    )
    server = uvicorn.Server(config)

    # Handle shutdown signals
    loop = asyncio.get_event_loop()

    def handle_shutdown():
        asyncio.create_task(shutdown(server, engine))

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, handle_shutdown)

    try:
        await server.serve()
    finally:
        await engine.stop()


async def shutdown(server: uvicorn.Server, engine) -> None:
    """Gracefully shutdown server and scraper."""
    logging.info("Shutting down...")
    server.should_exit = True
    await engine.stop()


def run_web_only(host: str, port: int, debug: bool) -> None:
    """Run web server only (no background scraping)."""
    uvicorn.run(
        "eventscout.web.app:app",
        host=host,
        port=port,
        reload=debug,
        log_level="debug" if debug else "info",
    )


def main() -> None:
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="EventScout - Bay Area Event Discovery",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  eventscout                    # Start web server with scraper
  eventscout --web-only         # Start web server only
  eventscout --scrape-now       # Run scrapers once and exit
  eventscout --debug            # Enable debug mode
        """,
    )
    parser.add_argument(
        "--host",
        default=settings.host,
        help=f"Host to bind to (default: {settings.host})",
    )
    parser.add_argument(
        "--port",
        "-p",
        type=int,
        default=settings.port,
        help=f"Port to bind to (default: {settings.port})",
    )
    parser.add_argument(
        "--debug",
        "-d",
        action="store_true",
        help="Enable debug mode with auto-reload",
    )
    parser.add_argument(
        "--web-only",
        action="store_true",
        help="Run web server without background scraper",
    )
    parser.add_argument(
        "--scrape-now",
        action="store_true",
        help="Run all scrapers once and exit",
    )
    parser.add_argument(
        "--source",
        "-s",
        help="Run a specific source (with --scrape-now)",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print canonical/source/deduplication counts and exit",
    )
    parser.add_argument(
        "--export-static",
        metavar="DIR",
        help="Render the site into DIR as static files and exit",
    )
    parser.add_argument(
        "--base-path",
        default="/",
        help="URL prefix the static export is served under (with --export-static)",
    )

    args = parser.parse_args()
    setup_logging(args.debug)

    logger = logging.getLogger(__name__)
    logger.info("EventScout starting...")

    # Ensure data directory exists
    settings.data_dir.mkdir(parents=True, exist_ok=True)

    if args.stats:
        from eventscout.database import Database

        db = Database()
        payload = db.get_deduplication_stats()
        payload["sources"] = [
            {
                "name": source.name,
                "last_scraped": source.last_scraped.isoformat() if source.last_scraped else None,
                "last_success": source.last_success,
                "events_found": source.events_found,
            }
            for source in db.get_all_sources()
        ]
        print(json.dumps(payload, indent=2))
        return

    if args.export_static:
        from pathlib import Path

        from eventscout.export import export_static

        summary = export_static(Path(args.export_static), base_path=args.base_path)
        print(json.dumps(summary, indent=2))
        return

    if args.scrape_now:
        from eventscout.scraper.engine import ScraperEngine

        async def scrape_once():
            engine = ScraperEngine()
            await engine.start()
            try:
                return await engine.run_once(args.source)
            finally:
                await engine.stop()

        results = asyncio.run(scrape_once())
        print(json.dumps(results, indent=2))
        if any(result.get("error") for result in results.values()):
            sys.exit(1)
        return

    if args.web_only:
        logger.info(f"Starting web server at http://{args.host}:{args.port}")
        run_web_only(args.host, args.port, args.debug)
    else:
        logger.info(f"Starting web server with scraper at http://{args.host}:{args.port}")
        asyncio.run(run_with_scraper(args.host, args.port, args.debug))


if __name__ == "__main__":
    main()
