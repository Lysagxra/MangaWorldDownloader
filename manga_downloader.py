"""A manga downloader and PDF generator for MangaWorld.

This module allows you to download manga chapters from a given manga URL, process each
chapter, and generate PDF files for the downloaded images.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import requests
from rich.console import Console
from rich.live import Live

from src.bundler import BundlerConfig, build_bundler_config, bundle_manga
from src.comic_generator import generate_comic_files
from src.config import DOWNLOAD_FOLDER, parse_arguments
from src.crawler_utils import (
    extract_chapter_links,
    extract_volume_info,
    fetch_page_images,
)
from src.download_utils import (
    download_chapter,
    download_cover,
    is_chapter_downloaded,
    run_in_parallel,
)
from src.format_utils import extract_manga_info
from src.general_utils import clear_terminal, fetch_page, validate_index_range
from src.metadata_utils import extract_manga_metadata, save_metadata
from src.progress_utils import (
    create_progress_bar,
    create_progress_table,
    create_select_items_list,
)

if TYPE_CHECKING:
    from bs4 import BeautifulSoup
    from rich.progress import Progress


def _save_manga_metadata(
    soup: BeautifulSoup,
    url: str,
    manga_name: str,
) -> Path:
    """Extract and save metadata.json for a manga without extra network calls."""
    manga_dir = Path(DOWNLOAD_FOLDER) / manga_name
    try:
        meta = extract_manga_metadata(soup, url)
        save_metadata(manga_dir, meta)
    except (OSError, ValueError, AttributeError, requests.RequestException) as exc:
        logging.warning("Could not save metadata for %s: %s", manga_name, exc)
    return manga_dir


async def _fetch_images_with_progress(
    title: str, chapter_urls: list[str]
) -> list[list[str]]:
    """Fetch chapter image URLs while displaying a Rich progress bar."""
    job_progress = create_progress_bar()
    progress_table = create_progress_table(title, job_progress)
    task = job_progress.add_task(
        f"[cyan]Fetching {len(chapter_urls)} chapter links",
        total=len(chapter_urls),
    )
    with Live(progress_table, refresh_per_second=10):
        return await fetch_page_images(
            chapter_urls,
            on_chapter_fetched=lambda: job_progress.advance(task),
        )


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


def _filter_pending_chapters(
    working_path: str,
    indexed_chapters: list[tuple[int, str]],
    *,
    overwrite: bool,
) -> tuple[list[tuple[int, str]], int]:
    """Exclude already downloaded chapters unless overwrite is enabled."""
    if overwrite:
        return indexed_chapters, 0

    pending = [
        (idx, url)
        for idx, url in indexed_chapters
        if not is_chapter_downloaded(working_path, idx)
    ]
    return pending, len(indexed_chapters) - len(pending)


def download_chapter_with_progress(  # pylint: disable=too-many-arguments
    manga_name: str,
    download_links: list[tuple[int, list[str]]] | list[list[str]],
    output_format: str | None = None,
    volume_name: str | None = None,
    bundler_config: BundlerConfig | None = None,
    *,
    overwrite: bool = False,
) -> None:
    """Download the chapters of a manga and display a progress bar.

    Optionally generate a PDF of the manga chapters if requested.
    """
    task_description = (
        manga_name if volume_name is None else f"{manga_name} - {volume_name}"
    )
    working_path = manga_name if volume_name is None else f"{manga_name}/{volume_name}"

    job_progress = create_progress_bar()
    progress_table = create_progress_table(task_description, job_progress)

    with Live(progress_table, refresh_per_second=10):
        if download_links:
            run_in_parallel(
                download_chapter,
                download_links,
                job_progress,
                working_path,
                overwrite=overwrite,
            )
        if output_format and bundler_config is None:
            single_file = volume_name is not None
            process_comic_generation(
                working_path,
                job_progress,
                single_file=single_file,
                output_format=output_format,
            )


async def process_volume(  # pylint: disable=too-many-arguments
    volume: dict,
    manga_info: tuple[str, str],
    output_format: str | None = None,
    bundler_config: BundlerConfig | None = None,
    *,
    overwrite: bool = False,
) -> None:
    """Process and download a single volume."""
    manga_name, _ = manga_info
    working_path = f"{manga_name}/{volume['name']}"
    indexed_chapters = list(enumerate(volume["chapters"]))
    pending, skipped = _filter_pending_chapters(
        working_path,
        indexed_chapters,
        overwrite=overwrite,
    )
    if skipped > 0:
        Console().print(
            f"[dim]Skipping {skipped} already downloaded chapter(s) "
            f"in {working_path}...[/dim]"
        )

    download_cover(volume["cover"], working_path)

    indexed_links: list[tuple[int, list[str]]] = []
    if pending:
        fetched = await _fetch_images_with_progress(
            f"{manga_name} - {volume['name']}",
            [chapter_url for _, chapter_url in pending],
        )
        indexed_links = [(idx, imgs) for (idx, _), imgs in zip(pending, fetched)]

    if indexed_links or (output_format and bundler_config is None):
        download_chapter_with_progress(
            manga_name,
            indexed_links,
            output_format=output_format,
            volume_name=volume["name"],
            bundler_config=bundler_config,
            overwrite=overwrite,
        )


async def process_volumes_download(  # pylint: disable=too-many-arguments
    soup: BeautifulSoup,
    manga_info: tuple[str, str],
    start_index: int | None = None,
    end_index: int | None = None,
    *,
    output_format: str | None = None,
    bundler_config: BundlerConfig | None = None,
    overwrite: bool = False,
) -> None:
    """Process selected manga volumes and download their chapters."""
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
            bundler_config=bundler_config,
            overwrite=overwrite,
        )


async def _process_flat_chapters(  # pylint: disable=too-many-arguments
    soup: BeautifulSoup,
    url: str,
    manga_name: str,
    start_index: int | None,
    end_index: int | None,
    *,
    output_format: str | None,
    bundler_config: BundlerConfig | None,
    overwrite: bool,
) -> None:
    """Download chapters in flat mode, skipping already completed ones."""
    chapter_urls = extract_chapter_links(soup)
    if not chapter_urls:
        logging.error("No chapters found on %s", url)
        return
    start_chapter, end_chapter = validate_index_range(
        start_index,
        end_index,
        length=len(chapter_urls),
    )
    pending, skipped = _filter_pending_chapters(
        manga_name,
        list(enumerate(chapter_urls[start_chapter:end_chapter], start=start_chapter)),
        overwrite=overwrite,
    )
    if skipped > 0:
        Console().print(
            f"[dim]Skipping {skipped} already downloaded chapter(s) "
            f"in {manga_name}...[/dim]"
        )

    indexed_links: list[tuple[int, list[str]]] = []
    if pending:
        indexed_links = [
            (idx, imgs)
            for (idx, _), imgs in zip(
                pending,
                await _fetch_images_with_progress(
                    manga_name,
                    [chapter_url for _, chapter_url in pending],
                ),
            )
        ]

    if indexed_links or (output_format and bundler_config is None):
        download_chapter_with_progress(
            manga_name,
            indexed_links,
            output_format=output_format,
            bundler_config=bundler_config,
            overwrite=overwrite,
        )


async def process_manga_download(  # pylint: disable=too-many-arguments
    url: str,
    start_index: int | None = None,
    end_index: int | None = None,
    *,
    output_format: str | None = None,
    volume_mode: bool = False,
    bundler_config: BundlerConfig | None = None,
    overwrite: bool = False,
) -> None:
    """Process the complete download and PDF generation workflow for a manga."""
    _, manga_name, _ = extract_manga_info(url)
    with Console().status(f"[cyan]Fetching {manga_name} page...[/cyan]"):
        soup = await fetch_page(url)

    manga_dir = _save_manga_metadata(soup, url, manga_name)
    effective_output_format = output_format if bundler_config is None else None

    if volume_mode:
        await process_volumes_download(
            soup,
            (manga_name, None),
            start_index,
            end_index,
            output_format=effective_output_format,
            bundler_config=bundler_config,
            overwrite=overwrite,
        )
    else:
        await _process_flat_chapters(
            soup,
            url,
            manga_name,
            start_index,
            end_index,
            output_format=effective_output_format,
            bundler_config=bundler_config,
            overwrite=overwrite,
        )

    if bundler_config is not None:
        bundle_manga(manga_dir, bundler_config)


async def main() -> None:
    """Initiate the manga download process from a given URL."""
    clear_terminal()
    args = parse_arguments()

    use_bundler = bool(
        getattr(args, "bundle", False)
        or getattr(args, "play_books", False)
        or (args.format == "epub")
    )
    bundler_config = None
    if use_bundler:
        bundler_config = build_bundler_config(args, default_format="epub")

    await process_manga_download(
        args.url,
        start_index=args.start,
        end_index=args.end,
        output_format=args.format,
        volume_mode=args.volume,
        bundler_config=bundler_config,
        overwrite=bool(getattr(args, "overwrite", False)),
    )


if __name__ == "__main__":
    asyncio.run(main())
