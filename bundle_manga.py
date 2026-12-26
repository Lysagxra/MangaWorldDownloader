"""Standalone CLI entry point for bundling manga chapters into EPUB, PDF, or CBZ."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from src.bundler import (
    BundleResult,
    build_bundler_config,
    bundle_manga,
    natural_sort_key,
)
from src.config import add_bundler_arguments
from src.version import get_version_string

logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the bundler CLI."""
    description = (
        "Bundle downloaded manga/webtoon chapters into EPUB 3 Fixed-Layout, "
        "streaming PDF, or CBZ."
    )
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "target",
        type=str,
        help="Path to a manga directory (or parent Downloads folder with --all).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Process every manga subdirectory inside target.",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=None,
        help="First chapter number to include (1-based).",
    )
    parser.add_argument(
        "--end",
        type=int,
        default=None,
        help="Last chapter number to include (1-based).",
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=["epub", "pdf", "cbz"],
        default=None,
        help="Output format (default: epub).",
    )
    add_bundler_arguments(parser, standalone=True)
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=get_version_string(),
    )
    return parser


def _format_size(path: Path) -> str:
    """Return human-readable MB size for a file path."""
    try:
        size_mb = path.stat().st_size / (1024 * 1024)
        return f"{size_mb:.1f} MB"
    except OSError:
        return "N/A"


def _print_summary(console: Console, entries: list[tuple[str, BundleResult]]) -> None:
    """Render a Rich table summarizing bundling results."""
    table = Table(title="Bundling Summary")
    table.add_column("Manga", style="bold cyan")
    table.add_column("Layout/Dir")
    table.add_column("Created", justify="right")
    table.add_column("Total Size", justify="right")
    table.add_column("Skipped", justify="right")

    for manga_name, result in entries:
        total_size = sum(
            Path(p).stat().st_size for p in result.created_files if Path(p).exists()
        )
        size_str = f"{total_size / (1024 * 1024):.1f} MB" if total_size else "0.0 MB"

        layout_dir_str = (
            f"{result.layout} ({result.direction.upper()})" if result.layout else "-"
        )
        table.add_row(
            manga_name,
            layout_dir_str,
            str(len(result.created_files)),
            size_str,
            str(len(result.skipped_files)),
        )

    console.print(table)

    for manga_name, result in entries:
        if result.created_files:
            console.print(f"\n[bold]{manga_name}[/bold] created files:")
            for file_path in result.created_files:
                p = Path(file_path)
                console.print(f"  • {p.name} ({_format_size(p)})")


def main(argv: list[str] | None = None) -> int:
    """Run the bundler CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )

    target_path = Path(args.target).expanduser().resolve()
    if not target_path.is_dir():
        Console(stderr=True).print(f"Error: '{target_path}' is not a valid directory.")
        return 1

    if args.all:
        manga_dirs = sorted(
            [
                d
                for d in target_path.iterdir()
                if d.is_dir() and not d.name.startswith(".")
            ],
            key=lambda d: natural_sort_key(d.name),
        )
    else:
        manga_dirs = [target_path]

    if not manga_dirs:
        Console(stderr=True).print("No manga directories found to process.")
        return 1

    config = build_bundler_config(args, default_format="epub")
    console = Console()
    results: list[tuple[str, BundleResult]] = []
    failed_count = 0

    for mdir in manga_dirs:
        current_config = config
        if args.all and getattr(args, "output_dir", None):
            output_subdir = Path(args.output_dir) / mdir.name
            current_config = dataclasses.replace(config, output_dir=output_subdir)

        try:
            result = bundle_manga(mdir, current_config)
            results.append((mdir.name, result))
        except (OSError, ValueError, RuntimeError):
            logger.exception("Failed to bundle %s", mdir.name)
            failed_count += 1
            results.append(
                (mdir.name, BundleResult(created_files=[], skipped_files=[]))
            )

    _print_summary(console, results)

    if 0 < failed_count == len(results):
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
