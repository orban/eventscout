"""Fetch Open Graph metadata from event URLs."""

import asyncio
import logging
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


@dataclass
class EventMetadata:
    """Metadata extracted from an event page."""

    description: str | None = None
    image_url: str | None = None
    title: str | None = None  # Fallback title from og:title


async def fetch_metadata(url: str, timeout: float = 10.0) -> EventMetadata:
    """Fetch Open Graph metadata from a URL.

    Uses og:description and og:image tags which are standard across
    most event sites (Eventbrite, Facebook, Partiful, etc.)
    """
    metadata = EventMetadata()

    if not url or not url.startswith("http"):
        return metadata

    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
            },
        ) as client:
            response = await client.get(url)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, "lxml")

            # Try og:description first, then meta description
            og_desc = soup.find("meta", property="og:description")
            if og_desc and og_desc.get("content"):
                metadata.description = og_desc["content"].strip()
            else:
                meta_desc = soup.find("meta", attrs={"name": "description"})
                if meta_desc and meta_desc.get("content"):
                    metadata.description = meta_desc["content"].strip()

            # Get og:image
            og_image = soup.find("meta", property="og:image")
            if og_image and og_image.get("content"):
                image_url = og_image["content"]
                # Make relative URLs absolute
                if not image_url.startswith("http"):
                    image_url = urljoin(url, image_url)
                metadata.image_url = image_url

            # Get og:title as fallback
            og_title = soup.find("meta", property="og:title")
            if og_title and og_title.get("content"):
                metadata.title = og_title["content"].strip()

    except httpx.TimeoutException:
        logger.debug(f"Timeout fetching metadata from {url}")
    except httpx.HTTPStatusError as e:
        logger.debug(f"HTTP error {e.response.status_code} fetching {url}")
    except Exception as e:
        logger.debug(f"Error fetching metadata from {url}: {e}")

    return metadata


async def fetch_metadata_batch(
    urls: list[str],
    max_concurrent: int = 5,
    timeout: float = 10.0,
) -> dict[str, EventMetadata]:
    """Fetch metadata for multiple URLs concurrently.

    Args:
        urls: List of URLs to fetch
        max_concurrent: Maximum concurrent requests
        timeout: Timeout per request in seconds

    Returns:
        Dict mapping URL to EventMetadata
    """
    semaphore = asyncio.Semaphore(max_concurrent)

    async def fetch_with_semaphore(url: str) -> tuple[str, EventMetadata]:
        async with semaphore:
            metadata = await fetch_metadata(url, timeout)
            return url, metadata

    tasks = [fetch_with_semaphore(url) for url in urls if url]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    metadata_map = {}
    for result in results:
        if isinstance(result, tuple):
            url, metadata = result
            metadata_map[url] = metadata
        # Skip exceptions silently - we logged them already

    return metadata_map
