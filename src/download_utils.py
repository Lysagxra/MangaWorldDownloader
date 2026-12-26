"""Utilities for handling file downloads with progress tracking."""
from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import requests
from requests import Response

from .config import (
    CHUNK_SIZE,
    DOWNLOAD_FOLDER,
    HEADERS,
    HTTP_STATUS_OK,
    IMAGE_FORMATS_FOR_PDF,
    MAX_WORKERS,
    PAGE_EXTENSIONS,
    SESSION,
    SESSION_LOG,
    TASK_COLOR,
    TIMEOUT,
    URL_FILENAME_REGEX,
)
from .file_utils import create_download_directory, write_file

if TYPE_CHECKING:
    from rich.progress import Progress

INCOMPLETE_MARKER = ".incomplete"
PAGE_MAX_RETRIES = 3


def is_chapter_downloaded(working_path: str, indx_chapter: int) -> bool:
    """Return True if a chapter folder exists, is complete, and has images."""
    chapter_dir = Path(DOWNLOAD_FOLDER) / working_path / f"Chapter {indx_chapter + 1}"
    if not chapter_dir.is_dir() or (chapter_dir / INCOMPLETE_MARKER).exists():
        return False

    return any(
        not entry.name.startswith(".")
        and entry.is_file()
        and entry.suffix.lower() in IMAGE_FORMATS_FOR_PDF
        and entry.stat().st_size > 0
        for entry in chapter_dir.iterdir()
    )


def manage_running_tasks(futures: dict, job_progress: Progress) -> None:
    """Manage the status of running tasks and update their progress."""
    while futures:
        for future in list(futures.keys()):
            if future.running() or future.done():
                task = futures.pop(future)
                job_progress.update(task, visible=True)


def _resolve_task_entry(indx: int, item: object, num_items: int) -> tuple[str, tuple]:
    """Return progress label and (chapter_index, payload) for an item."""
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], int):
        chapter_indx, payload = item
        return f"[{TASK_COLOR}]Chapter {chapter_indx + 1}", (chapter_indx, payload)
    return f"[{TASK_COLOR}]Chapter {indx + 1}/{num_items}", (indx, item)


def run_in_parallel(
    func: callable,
    items: list,
    job_progress: Progress,
    *args: tuple,
    **kwargs: object,
) -> None:
    """Execute a function in parallel for a list of items, updating progress."""
    num_items = len(items)
    futures = {}

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        overall_task = job_progress.add_task(
            f"[{TASK_COLOR}]Progress",
            total=num_items,
            visible=True,
        )
        for indx, item in enumerate(items):
            label, item_info = _resolve_task_entry(indx, item, num_items)
            task = job_progress.add_task(label, total=100, visible=False)
            future = executor.submit(
                func,
                item_info,
                *args,
                (job_progress, task, overall_task),
                **kwargs,
            )
            futures[future] = task
            manage_running_tasks(futures, job_progress)


def download_page(
    response: Response,
    page: int,
    extension: str,
    download_path: str,
) -> bool:
    """Atomically download a single page of a chapter. Return True on success."""
    target_dir = Path(download_path)
    final_path = target_dir / f"{page}{extension}"
    tmp_path = target_dir / f".{page}{extension}.tmp"

    try:
        with tmp_path.open("wb") as file:
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if chunk is not None:
                    file.write(chunk)
        tmp_path.replace(final_path)
        return True

    except (requests.exceptions.RequestException, OSError) as req_err:
        tmp_path.unlink(missing_ok=True)
        log_message = f"Failed to download page {page}: {req_err}"
        logging.warning(log_message)
        write_file(SESSION_LOG, mode="a", content=log_message)
        return False


def _download_page_with_retry(
    url: str,
    page: int,
    extension: str,
    download_path: Path,
) -> bool:
    """Fetch and atomically save a chapter page, retrying transient failures."""
    req_headers = {**HEADERS, "Referer": "https://www.mangaworld.me/"}
    for attempt in range(PAGE_MAX_RETRIES):
        try:
            response = SESSION.get(
                url,
                stream=True,
                headers=req_headers,
                timeout=TIMEOUT,
            )
            response.raise_for_status()
            if download_page(response, page, extension, download_path):
                return True
        except requests.exceptions.RequestException as req_err:
            logging.warning(
                "Page %d attempt %d/%d failed: %s",
                page,
                attempt + 1,
                PAGE_MAX_RETRIES,
                req_err,
            )
        if attempt < PAGE_MAX_RETRIES - 1:
            time.sleep(attempt + 1)
    return False


def attempt_download_page(
    page: int,
    base_download_link: str,
    download_path: str,
) -> bool:
    """Attempt downloading a page by testing all possible extensions.

    Returns True if download succeeded, False otherwise.
    """
    for extension in PAGE_EXTENSIONS:
        cleaned_base_link = re.sub(URL_FILENAME_REGEX, "", base_download_link)
        test_download_link = f"{cleaned_base_link}{page}{extension}"

        try:
            response = SESSION.get(
                test_download_link,
                stream=True,
                headers=HEADERS,
                timeout=TIMEOUT,
            )
            if response.status_code == HTTP_STATUS_OK:
                download_page(
                    response,
                    page,
                    extension,
                    download_path,
                )
                return True

        except requests.exceptions.RequestException as req_err:
            logging.warning("Failed attempt with %s: %s", test_download_link, req_err)
            continue

    # Every possible extension failed
    return False


def _download_chapter_pages(
    image_urls: list[str],
    download_path: Path,
    progress_info: tuple,
    indx_chapter: int,
    *,
    overwrite: bool,
) -> bool:
    """Download missing pages for a chapter. Return True if any page failed."""
    job_progress, task = progress_info
    had_errors = False
    total_pages = len(image_urls)

    for page, url in enumerate(image_urls, start=1):
        extension = Path(url.split("?")[0]).suffix
        final_path = download_path / f"{page}{extension}"
        if overwrite or not (final_path.is_file() and final_path.stat().st_size > 0):
            if not _download_page_with_retry(url, page, extension, download_path):
                had_errors = True
                logging.error("Chapter %d: page %d failed", indx_chapter + 1, page)

        job_progress.update(task, completed=(page / total_pages) * 100)

    return had_errors


def download_chapter(
    item_info: tuple,
    manga_name: str,
    task_info: tuple,
    *,
    overwrite: bool = False,
) -> None:
    """Download all pages for a specific manga chapter and update progress."""
    job_progress, task, overall_task = task_info
    indx_chapter, image_urls = item_info

    if not image_urls:
        logging.error("Chapter %d has no page images; skipping.", indx_chapter + 1)
        job_progress.update(task, completed=100, visible=False)
        job_progress.advance(overall_task)
        return

    download_path = Path(create_download_directory(manga_name, indx_chapter))
    marker = download_path / INCOMPLETE_MARKER
    marker.touch()

    had_errors = _download_chapter_pages(
        image_urls,
        download_path,
        (job_progress, task),
        indx_chapter,
        overwrite=overwrite,
    )
    if had_errors:
        logging.warning(
            "Chapter %d incomplete; kept %s marker for resume.",
            indx_chapter + 1,
            INCOMPLETE_MARKER,
        )
    else:
        marker.unlink(missing_ok=True)

    job_progress.update(task, completed=100, visible=False)
    job_progress.advance(overall_task)


def download_cover(url: str | None, volume_path: str) -> None:
    """Save the volume cover so that it becomes the first page."""
    if not url:
        logging.warning("No cover found for %s", volume_path)
        return

    folder = Path(DOWNLOAD_FOLDER) / volume_path
    folder.mkdir(parents=True, exist_ok=True)
    extension = Path(url.split("?")[0]).suffix

    try:
        response = SESSION.get(url, headers=HEADERS, timeout=TIMEOUT)
        response.raise_for_status()
        (folder / f"00 - Copertina{extension}").write_bytes(response.content)
    except requests.exceptions.RequestException as req_err:
        logging.warning("Cover download failed: %s", req_err)
