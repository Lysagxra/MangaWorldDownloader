"""A manga downloader and PDF generator for MangaWorld.

This module allows you to download manga chapters from a given manga URL, process each
chapter, and generate PDF files for the downloaded images.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
from rich.live import Live

from src.comic_generator import generate_comic_files
from src.config import DOWNLOAD_FOLDER, parse_arguments
from src.crawler_utils import (
    extract_chapter_links,
    extract_volume_info,
    fetch_page_images,
)
from src.download_utils import download_chapter, download_cover, run_in_parallel
from src.format_utils import extract_manga_info
from src.general_utils import clear_terminal, fetch_page, validate_index_range
from src.progress_utils import (
    create_progress_bar,
    create_progress_table,
    create_select_items_list,
)

if TYPE_CHECKING:
    from bs4 import BeautifulSoup
    from rich.progress import Progress


def process_comic_generation(
    manga_name: str,
    job_progress: Progress,
    *,
    single_file: bool = False,
    output_format: str = "pdf",
) -> None:
    """Process the generation of comic files for a specific manga."""
    manga_parent_folder = Path(DOWNLOAD_FOLDER) / manga_name
    generate_comic_files(
        str(manga_parent_folder),
        job_progress,
        single_file=single_file,
        output_format=output_format,
    )


def download_chapter_with_progress(
    manga_name: str,
    download_links: list[list[str]],
    output_format: str | None = None,
    volume_name: str | None = None,
) -> None:
    """Download the chapters of a manga and displays a progress bar.

    Optionally generate a PDF of the manga chapters if requested.
    """
    task_description = (
        manga_name if volume_name is None else f"{manga_name} - {volume_name}"
    )
    working_path = manga_name if volume_name is None else f"{manga_name}/{volume_name}"

    job_progress = create_progress_bar()
    progress_table = create_progress_table(task_description, job_progress)

    with Live(progress_table, refresh_per_second=10):
        run_in_parallel(
            download_chapter,
            download_links,
            job_progress,
            working_path,
        )
        if output_format:
            single_file = volume_name is not None
            process_comic_generation(
                working_path,
                job_progress,
                single_file=single_file,
                output_format=output_format,
            )


async def process_volume(
    volume: dict,
    manga_info: tuple[str, str],
    output_format: str | None = None,
) -> None:
    """Process and downloads a single volume."""
    manga_name, _ = manga_info
    download_links = await fetch_page_images(volume["chapters"])
    download_cover(volume["cover"], f"{manga_name}/{volume['name']}")

    download_chapter_with_progress(
        manga_name,
        download_links,
        output_format=output_format,
        volume_name=volume["name"],
    )


async def process_volumes_download(
    soup: BeautifulSoup,
    manga_info: tuple[str, str],
    start_index: int | None = None,
    end_index: int | None = None,
    output_format: str | None = None,
) -> None:
    """Process selected manga volumes and downloads their chapters."""
    volumes = extract_volume_info(soup)
    volume_names = [volume["name"] for volume in volumes]

    # Specify an interval of volumes
    if start_index is not None or end_index is not None:
        start_volume, end_volume = validate_index_range(
            start_index,
            end_index,
            length=len(volumes),
        )
        selected_volumes = volumes[start_volume:end_volume]

    else:
        selected_indexes = create_select_items_list(volume_names)
        selected_volumes = [volumes[indx] for indx in selected_indexes]

    # Download selected volumes
    for volume in selected_volumes:
        await process_volume(
            volume,
            manga_info,
            output_format=output_format,
        )


async def process_manga_download(
    url: str,
    start_index: int | None = None,
    end_index: int | None = None,
    *,
    output_format: str | None = None,
    volume_mode: bool = False,
) -> None:
    """Process the complete download and PDF generation workflow for a manga."""
    _, manga_name, manga_slug = extract_manga_info(url)
    soup = await fetch_page(url)

    if volume_mode:
        await process_volumes_download(
            soup,
            (manga_name, None),
            start_index,
            end_index,
            output_format=output_format,
        )

    else:
        chapter_urls = extract_chapter_links(soup)
        if not chapter_urls:
            logging.error("No chapters found on %s", url)
            return
        start_chapter, end_chapter = validate_index_range(
            start_index,
            end_index,
            length=len(chapter_urls),
        )
        download_links = await fetch_page_images(
            chapter_urls[start_chapter:end_chapter],
        )
        download_chapter_with_progress(
            manga_name,
            download_links,
            output_format=output_format,
        )


async def main() -> None:
    """Initiate the manga download process from a given URL."""
    clear_terminal()
    args = parse_arguments()
    await process_manga_download(
        args.url,
        start_index=args.start,
        end_index=args.end,
        output_format=args.format,
        volume_mode=args.volume,
    )


if __name__ == "__main__":
    asyncio.run(main())
