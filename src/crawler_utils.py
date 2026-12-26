"""Asynchronous utility functions for crawling manga chapters and extracting metadata.

This module provides high-level helpers to:
    - Retrieve chapter URLs and the corresponding number of pages.
    - Normalize chapter URLs depending on manga type (e.g., Manga, Manhwa).
    - Extract the manga type from embedded script data.
    - Fetch download links for individual chapter pages.
    - Collect cleaned download links for multiple chapters.

Intended to be used in combination with download utilities to provide a complete
pipeline for scraping and downloading manga content.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import TYPE_CHECKING

import aiohttp
from aiohttp import ClientSession
from bs4 import BeautifulSoup

if TYPE_CHECKING:
    from collections.abc import Callable

from .config import (
    FETCH_HEADERS,
    FIRST_PAGE_SUFFIX_REGEX,
    MANGA_LIKE,
    MANGA_TYPE_REGEX,
    MAX_RETRIES,
    TIMEOUT,
    WAIT_TIME_RETRIES,
)
from .general_utils import check_real_page, fetch_page


async def fetch_chapter_data(chapter_url: str, session: ClientSession) -> tuple:
    """Fetch the number of pages for a given chapter URL, retrying if necessary."""
    session.headers.update(FETCH_HEADERS)
    for attempt in range(MAX_RETRIES):
        try:
            async with session.get(chapter_url, timeout=TIMEOUT) as response:
                soup = BeautifulSoup(await response.text(), "html.parser")
                validated_soup = await check_real_page(soup, session, TIMEOUT)
                page_item = validated_soup.find(
                    "select",
                    {"class": "page custom-select"},
                )
                if page_item:
                    option_text = page_item.find("option").get_text()
                    num_pages = option_text.rstrip("/").split("/")[-1]
                    return chapter_url, num_pages  # Page count found

        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

        if attempt < MAX_RETRIES - 1:
            delay = random.uniform(1, WAIT_TIME_RETRIES - 1)  # noqa: S311
            await asyncio.sleep(delay)

    logging.error("Failed to fetch chapter data for %s", chapter_url)
    return None, None


async def get_chapter_urls_and_pages(
    soup: BeautifulSoup,
    session: ClientSession,
) -> tuple:
    """Extract chapter URLs and the corresponding number of pages."""
    chapter_items = soup.find_all("a", {"class": "chap", "title": True})
    tasks = []

    # Create a list of tasks only for chapters that contain the match
    for chapter_item in chapter_items:
        chapter_url = chapter_item["href"]
        if "/read/" in chapter_url:
            tasks.append(fetch_chapter_data(chapter_url, session))

    results = await asyncio.gather(*tasks)

    # Filter out None results (failed requests) and unpack results
    chapter_urls = []
    pages_per_chapter = []

    for result in results:
        if result[0]:
            chapter_urls.append(result[0])
            pages_per_chapter.append(result[1])

    # Return chapter URLs and pages, both in reverse order
    return chapter_urls[::-1], pages_per_chapter[::-1]


async def extract_chapters_info(soup: BeautifulSoup) -> tuple:
    """Extract chapter URLs and page numbers."""
    async with aiohttp.ClientSession() as session:
        chapter_urls, pages_per_chapter = await get_chapter_urls_and_pages(
            soup,
            session,
        )
        return chapter_urls, pages_per_chapter


def generate_chapter_url(chapter_url: str, manga_type: str) -> str | None:
    """Return the normalized chapter URL based on manga type, or None if unsupported."""
    if manga_type in MANGA_LIKE:
        return f"{chapter_url}/1"

    # Manhwa are paginated differently by default. The URL below adjusts it to behave
    # like a Manga, displaying one image per page.
    if manga_type == "Manhwa":
        return chapter_url.replace("?style=list", "/1?style=pages")

    logging.warning("Manga type '%s' is not supported", manga_type)
    return None


async def fetch_download_link(
    chapter_url: str,
    session: ClientSession,
    manga_type: str | None = None,
) -> str | None:
    """Fetch the download link for the first image in a chapter page."""
    if manga_type is None:
        logging.warning("Manga type not found.")
        return None

    url_to_fetch = generate_chapter_url(chapter_url, manga_type)

    for attempt in range(MAX_RETRIES):
        try:
            async with session.get(url_to_fetch, timeout=TIMEOUT) as response:
                soup = BeautifulSoup(await response.text(), "html.parser")
                validated_soup = await check_real_page(soup, session, TIMEOUT)
                img_items = validated_soup.find_all("img", {"class": "img-fluid"})

                # Download link found
                if img_items:
                    return img_items[-1]["src"]

        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

        # Delay before retrying, but not after the last attempt
        if attempt < MAX_RETRIES - 1:
            delay = 1 + random.uniform(0, WAIT_TIME_RETRIES)  # noqa: S311
            await asyncio.sleep(delay)

    logging.error("Failed to fetch download link for %s", chapter_url)
    return None


async def extract_download_links(
    chapter_urls: list[str],
    start_index: int,
    end_index: int,
    manga_type: str,
) -> list[str]:
    """Extract the download links for a list of chapter URLs."""
    async with aiohttp.ClientSession(headers=FETCH_HEADERS) as session:
        tasks = [
            fetch_download_link(chapter_url, session, manga_type=manga_type)
            for chapter_url in chapter_urls
        ]

        # Wait for all tasks to complete and filter out None values
        download_links = await asyncio.gather(*tasks)

        # Remove the suffix from each download link
        return [
            re.sub(FIRST_PAGE_SUFFIX_REGEX, "", download_link)
            for download_link in download_links[start_index:end_index]
            if download_link
        ]


def extract_manga_type(soup: BeautifulSoup, manga_slug: str) -> str | None:
    """Extract the type of manga (e.g., "Manga") from the page's script content."""
    script_items = soup.find_all("script")
    script_text = script_items[-1].get_text()

    # Build the regex pattern to find the manga data based on its slug
    manga_slug_pattern = rf'"slug":"{manga_slug}".*?"typeT":\s*"[^"]*"'
    slug_match = re.search(manga_slug_pattern, script_text)

    # If the manga_slug is found, extract the part containing the typeT
    if slug_match:
        manga_slug_text = slug_match.group(0)
        type_match = re.search(MANGA_TYPE_REGEX, manga_slug_text)

        # Return the manga type if found, otherwise return None
        if type_match:
            return type_match.group(1)

    return None


def extract_volume_number(name: str) -> int:
    """Extract volume number by title."""
    match = re.search(r"\d+", name)
    return int(match.group()) if match else 0


# Parsers for the redesigned MangaWorld site.
def extract_chapter_links(container: BeautifulSoup) -> list[str]:
    """Return chapter URLs in reading order (the site lists newest first)."""
    return [a["href"] for a in container.select("a.ch[href*='/read/']")][::-1]


def extract_volume_info(soup: BeautifulSoup) -> list[dict]:
    """Extract the volumes and their chapter URLs."""
    volumes = []
    for vol in soup.select("div.volume"):
        name = vol.select_one(".volume-name")
        chapters = extract_chapter_links(vol)
        if name and chapters:
            volumes.append(
                {
                    "name": name.get_text(strip=True),
                    "chapters": chapters,
                    "cover": (img := vol.select_one("img[data-cover]"))
                    and img["data-cover"],
                },
            )

    if not volumes:
        logging.error("The selected link doesn't have available volumes.")

    volumes.sort(key=lambda v: extract_volume_number(v["name"]))
    return volumes


async def fetch_page_images(
    chapter_urls: list[str],
    *,
    on_chapter_fetched: Callable[[], None] | None = None,
) -> list[list[str]]:
    """Return the image URLs of every chapter, in the given order."""
    limit = asyncio.Semaphore(4)

    async def fetch(url: str) -> list[str]:
        try:
            for attempt in range(3):
                async with limit:
                    soup = await fetch_page(
                        url,
                        TIMEOUT,
                        retries=3,
                        exit_on_error=False,
                    )
                found = soup.select("img.reader-page[src]") if soup else []
                images = [img["src"] for img in found]
                if images:
                    return images
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
            logging.error("No page images found at %s", url)
            return []
        finally:
            if on_chapter_fetched is not None:
                on_chapter_fetched()

    return await asyncio.gather(*(fetch(url) for url in chapter_urls))
