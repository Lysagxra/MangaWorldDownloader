"""Utilities for handling file downloads with progress tracking."""
from __future__ import annotations

import logging
import re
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


def manage_running_tasks(futures: dict, job_progress: Progress) -> None:
    """Manage the status of running tasks and update their progress."""
    while futures:
        for future in list(futures.keys()):
            if future.running() or future.done():
                task = futures.pop(future)
                job_progress.update(task, visible=True)


def run_in_parallel(
    func: callable,
    items: list,
    job_progress: Progress,
    *args: tuple,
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
            task = job_progress.add_task(
                f"[{TASK_COLOR}]Chapter {indx + 1}/{num_items}",
                total=100,
                visible=False,
            )
            task_info = job_progress, task, overall_task
            item_info = indx, item
            future = executor.submit(func, item_info, *args, task_info)
            futures[future] = task
            manage_running_tasks(futures, job_progress)


def download_page(
    response: Response,
    page: int,
    extension: str,
    download_path: str,
) -> None:
    """Download a single page of a chapter."""
    filename = f"{page}{extension}"
    final_path = Path(download_path) / filename

    try:
        with Path(final_path).open("wb") as file:
            for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                if chunk is not None:
                    file.write(chunk)

    except requests.exceptions.RequestException as req_err:
        log_message = f"Failed to download page {page}: {req_err}"
        logging.warning(log_message)
        write_file(SESSION_LOG, mode="a", content=log_message)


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


def download_chapter(
    item_info: tuple,
    manga_name: str,
    task_info: tuple,
) -> None:
    """Download all pages for a specific manga chapter and updates the progress."""
    job_progress, task, overall_task = task_info
    indx_chapter, image_urls = item_info

    download_path = create_download_directory(manga_name, indx_chapter)

    for page, url in enumerate(image_urls, start=1):
        extension = Path(url.split("?")[0]).suffix
        try:
            response = SESSION.get(
                url,
                stream=True,
                headers={**HEADERS, "Referer": "https://www.mangaworld.me/"},
                timeout=TIMEOUT,
            )
            response.raise_for_status()
            download_page(response, page, extension, download_path)

        except requests.exceptions.RequestException:
            logging.exception("Chapter %d: page %d failed", indx_chapter + 1, page)

        job_progress.update(task, completed=(page / len(image_urls)) * 100)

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
