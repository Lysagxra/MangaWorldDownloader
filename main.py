"""Main module of the project.

This module facilitates the downloading of manga from a list of URLs and optionally
generates PDFs after the download.
"""

import asyncio
from argparse import Namespace

from manga_downloader import process_manga_download
from src.bundler import build_bundler_config
from src.config import SESSION_LOG, URLS_FILE, parse_arguments
from src.file_utils import read_file, write_file
from src.general_utils import clear_terminal


async def process_urls(urls: list[str], args: Namespace) -> None:
    """Validate and downloads items for a list of URLs."""
    use_bundler = bool(
        getattr(args, "bundle", False)
        or getattr(args, "play_books", False)
        or args.format == "epub"
    )
    bundler_config = (
        build_bundler_config(args, default_format="epub") if use_bundler else None
    )

    for url in urls:
        await process_manga_download(
            url,
            output_format=args.format,
            bundler_config=bundler_config,
            overwrite=bool(getattr(args, "overwrite", False)),
        )


async def main() -> None:
    """Run the script."""
    # Clear the terminal and session log file
    clear_terminal()
    write_file(SESSION_LOG)

    # Parse arguments
    args = parse_arguments(common_only=True)

    # Read and process URLs, ignoring empty lines
    urls = [url.strip() for url in read_file(URLS_FILE) if url.strip()]
    await process_urls(urls, args=args)

    # Clear URLs file
    write_file(URLS_FILE)


if __name__ == "__main__":
    asyncio.run(main())
