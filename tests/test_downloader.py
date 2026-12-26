"""Unit tests for chapter numbering, resume/skip, and range validation."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from bs4 import BeautifulSoup

import manga_downloader
from src import download_utils, file_utils
from src.general_utils import validate_index_range


class _FakeResponse:
    """Minimal streaming HTTP response mock."""

    def __init__(self, payload: bytes = b"imgdata") -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        """No-op success response."""

    def iter_content(self, chunk_size: int = 16384):  # noqa: ARG002
        """Yield payload as a single chunk."""
        del chunk_size
        yield self._payload


def _make_task_info():
    progress = MagicMock()
    return progress, "task-id", "overall-id"


class TestValidateIndexRange(unittest.TestCase):
    """Tests for validate_index_range bounds checks."""

    def test_single_chapter_range(self):
        """Accept single chapter selection and return zero-based slice."""
        self.assertEqual(validate_index_range(251, 251, 700), (250, 251))

    def test_invalid_end_index_exits(self):
        """Reject end_index outside 1..length."""
        with self.assertRaises(SystemExit):
            validate_index_range(1, 701, 700)
        with self.assertRaises(SystemExit):
            validate_index_range(None, 0, 700)


class TestDownloadResumeAndNumbering(unittest.TestCase):
    """Tests for chapter skip, page resume, atomic writes, and numbering."""

    def test_is_chapter_downloaded_states(self):
        """Check missing, empty, incomplete, and complete chapter folders."""
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(download_utils, "DOWNLOAD_FOLDER", tmp):
                self.assertFalse(download_utils.is_chapter_downloaded("Naruto", 0))

                ch_dir = Path(tmp) / "Naruto" / "Chapter 1"
                ch_dir.mkdir(parents=True)
                self.assertFalse(download_utils.is_chapter_downloaded("Naruto", 0))

                img = ch_dir / "1.png"
                img.write_bytes(b"png")
                self.assertTrue(download_utils.is_chapter_downloaded("Naruto", 0))

                marker = ch_dir / download_utils.INCOMPLETE_MARKER
                marker.touch()
                self.assertFalse(download_utils.is_chapter_downloaded("Naruto", 0))

    def test_empty_image_urls_skips_folder_creation(self):
        """Do not create an empty Chapter directory when image_urls is empty."""
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.object(download_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(file_utils, "DOWNLOAD_FOLDER", tmp),
            ):
                download_utils.download_chapter(
                    (250, []),
                    "Naruto",
                    _make_task_info(),
                )
                self.assertFalse((Path(tmp) / "Naruto" / "Chapter 251").exists())

    def test_page_level_resume_and_marker_cleanup(self):
        """Skip existing non-empty page and clear marker on full success."""
        with tempfile.TemporaryDirectory() as tmp:
            ch_dir = Path(tmp) / "Naruto" / "Chapter 251"
            ch_dir.mkdir(parents=True)
            existing = ch_dir / "1.png"
            existing.write_bytes(b"old-page-1")
            (ch_dir / download_utils.INCOMPLETE_MARKER).touch()

            mock_get = MagicMock(return_value=_FakeResponse(b"new-page-2"))
            with (
                patch.object(download_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(file_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(download_utils.SESSION, "get", mock_get),
            ):
                download_utils.download_chapter(
                    (250, ["https://cdn/1.png", "https://cdn/2.png"]),
                    "Naruto",
                    _make_task_info(),
                )

            self.assertEqual(mock_get.call_count, 1)
            self.assertEqual(mock_get.call_args.args[0], "https://cdn/2.png")
            self.assertEqual(existing.read_bytes(), b"old-page-1")
            self.assertEqual((ch_dir / "2.png").read_bytes(), b"new-page-2")
            self.assertFalse((ch_dir / download_utils.INCOMPLETE_MARKER).exists())

    def test_marker_kept_when_page_fails(self):
        """Keep .incomplete marker when a page fails after all retries."""
        with tempfile.TemporaryDirectory() as tmp:
            failing = MagicMock(side_effect=requests.exceptions.ConnectionError("boom"))
            with (
                patch.object(download_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(file_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(download_utils.SESSION, "get", failing),
                patch.object(download_utils.time, "sleep"),
            ):
                download_utils.download_chapter(
                    (250, ["https://cdn/1.png"]),
                    "Naruto",
                    _make_task_info(),
                )

            ch_dir = Path(tmp) / "Naruto" / "Chapter 251"
            self.assertTrue((ch_dir / download_utils.INCOMPLETE_MARKER).exists())
            self.assertFalse((ch_dir / "1.png").exists())
            self.assertFalse((ch_dir / ".1.png.tmp").exists())
            self.assertEqual(failing.call_count, download_utils.PAGE_MAX_RETRIES)

    def test_start_end_251_creates_chapter_251_not_chapter_1(self):
        """Pass real chapter index (250) when downloading --start 251 --end 251."""
        with tempfile.TemporaryDirectory() as tmp:
            chapter_urls = [f"https://site/read/{i}" for i in range(1, 301)]
            fetched_urls: list[str] = []

            async def fake_fetch_page(_url):
                return BeautifulSoup("<html></html>", "html.parser")

            async def fake_fetch_images(urls, on_chapter_fetched=None):
                fetched_urls.extend(urls)
                if on_chapter_fetched:
                    for _ in urls:
                        on_chapter_fetched()
                return [["https://cdn/251-1.png"] for _ in urls]

            mock_get = MagicMock(return_value=_FakeResponse(b"page-251"))
            with (
                patch.object(manga_downloader, "DOWNLOAD_FOLDER", tmp),
                patch.object(download_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(file_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(manga_downloader, "fetch_page", fake_fetch_page),
                patch.object(
                    manga_downloader,
                    "extract_chapter_links",
                    return_value=chapter_urls,
                ),
                patch.object(manga_downloader, "fetch_page_images", fake_fetch_images),
                patch.object(manga_downloader, "_save_manga_metadata") as mock_meta,
                patch.object(download_utils.SESSION, "get", mock_get),
            ):
                mock_meta.return_value = Path(tmp) / "Naruto"
                asyncio.run(
                    manga_downloader.process_manga_download(
                        "https://www.mangaworld.me/manga/1345/naruto",
                        start_index=251,
                        end_index=251,
                    )
                )

            self.assertEqual(fetched_urls, ["https://site/read/251"])
            self.assertFalse((Path(tmp) / "Naruto" / "Chapter 1").exists())
            self.assertTrue(
                (Path(tmp) / "Naruto" / "Chapter 251" / "1.png").is_file()
            )

    def test_chapter_skip_and_overwrite(self):
        """Skip complete chapters, fetch missing/incomplete, honor overwrite."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "Naruto"
            (base / "Chapter 1").mkdir(parents=True)
            (base / "Chapter 1" / "1.png").write_bytes(b"ch1")
            (base / "Chapter 2").mkdir(parents=True)
            (base / "Chapter 2" / "1.png").write_bytes(b"ch2")
            (base / "Chapter 2" / download_utils.INCOMPLETE_MARKER).touch()

            chapter_urls = [
                "https://site/read/1",
                "https://site/read/2",
                "https://site/read/3",
            ]
            fetched_urls: list[str] = []

            async def fake_fetch_page(_url):
                return BeautifulSoup("<html></html>", "html.parser")

            async def fake_fetch_images(urls, on_chapter_fetched=None):
                fetched_urls.extend(urls)
                if on_chapter_fetched:
                    for _ in urls:
                        on_chapter_fetched()
                return [["https://cdn/1.png"] for _ in urls]

            mock_get = MagicMock(return_value=_FakeResponse(b"new-img"))
            with (
                patch.object(manga_downloader, "DOWNLOAD_FOLDER", tmp),
                patch.object(download_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(file_utils, "DOWNLOAD_FOLDER", tmp),
                patch.object(manga_downloader, "fetch_page", fake_fetch_page),
                patch.object(
                    manga_downloader,
                    "extract_chapter_links",
                    return_value=chapter_urls,
                ),
                patch.object(manga_downloader, "fetch_page_images", fake_fetch_images),
                patch.object(manga_downloader, "_save_manga_metadata") as mock_meta,
                patch.object(download_utils.SESSION, "get", mock_get),
            ):
                mock_meta.return_value = base
                asyncio.run(
                    manga_downloader.process_manga_download(
                        "https://www.mangaworld.me/manga/1345/naruto",
                    )
                )
                self.assertEqual(
                    fetched_urls,
                    ["https://site/read/2", "https://site/read/3"],
                )
                self.assertEqual((base / "Chapter 1" / "1.png").read_bytes(), b"ch1")
                self.assertEqual((base / "Chapter 2" / "1.png").read_bytes(), b"ch2")
                self.assertFalse(
                    (base / "Chapter 2" / download_utils.INCOMPLETE_MARKER).exists()
                )
                self.assertEqual(
                    (base / "Chapter 3" / "1.png").read_bytes(), b"new-img"
                )

                fetched_urls.clear()
                asyncio.run(
                    manga_downloader.process_manga_download(
                        "https://www.mangaworld.me/manga/1345/naruto",
                        overwrite=True,
                    )
                )
                self.assertEqual(fetched_urls, chapter_urls)
                self.assertEqual(
                    (base / "Chapter 1" / "1.png").read_bytes(), b"new-img"
                )


if __name__ == "__main__":
    unittest.main()
