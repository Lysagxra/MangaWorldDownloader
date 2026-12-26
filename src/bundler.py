"""Orchestrator for bundling downloaded manga chapters into EPUB, PDF, or CBZ."""

from __future__ import annotations

import logging
import os
import re
from argparse import Namespace
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from .config import IMAGE_FORMATS_FOR_PDF
from .image_processor import (
    ProcessedPage,
    ProcessingOptions,
    detect_layout_and_direction,
    iter_manga_pages,
    iter_webtoon_pages,
    process_cover_image,
)
from .metadata_utils import MangaMetadata, ensure_metadata
from .packagers import BasePackager, BundleMetadata, create_packager

logger = logging.getLogger(__name__)

_INVALID_FILENAME_RE = re.compile(r'[\\/:*?"<>|]+')
_PLAY_BOOKS_MAX_MB = 95.0
_PLAY_BOOKS_MAX_DIM = 3200
_SIZE_SAFETY_FACTOR = 0.94


@dataclass
class ChapterSource:
    """Represents a single chapter directory and its images."""

    index: int
    name: str
    path: Path
    volume_name: str | None = None
    images: list[Path] = field(default_factory=list)


@dataclass
class BundlePlan:
    """Defines a logical group of chapters to be bundled together."""

    name: str
    volume_number: int | None
    chapters: list[ChapterSource]
    cover_path: Path | None = None


@dataclass
class BundlerConfig:  # pylint: disable=too-many-instance-attributes
    """Configuration options for the bundling process."""

    output_format: str = "epub"
    group_by: str = "auto"
    chapters_per_volume: int | None = None
    max_size_mb: float | None = None
    start: int | None = None
    end: int | None = None
    output_dir: Path | None = None
    overwrite: bool = False
    play_books: bool = False
    url: str | None = None
    refresh_metadata: bool = False
    offline: bool = False
    include_covers: bool = True
    organize_volumes: bool = False
    processing: ProcessingOptions = field(default_factory=ProcessingOptions)


@dataclass
class BundleResult:
    """Result of the bundling operation."""

    created_files: list[Path] = field(default_factory=list)
    skipped_files: list[Path] = field(default_factory=list)
    layout: str = "manga"
    direction: str = "rtl"


def natural_sort_key(text: str) -> list[int | str]:
    """Splits text into alternating non-digit and digit parts for natural sorting."""
    return [
        int(part) if part.isdigit() else part.lower()
        for part in re.split(r"(\d+)", text)
    ]


def sanitize_filename(name: str) -> str:
    """Sanitizes a string to be safe as a filename."""
    name = _INVALID_FILENAME_RE.sub("-", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name or "manga"


def build_bundler_config(
    args: Namespace, *, default_format: str | None = None
) -> BundlerConfig:
    """Builds a BundlerConfig from command-line arguments."""
    processing = ProcessingOptions(
        layout=getattr(args, "layout", None) or "auto",
        spread_mode=getattr(args, "spread_mode", None) or "auto",
        direction=getattr(args, "direction", None) or "auto",
        webtoon_ratio=getattr(args, "webtoon_ratio", None)
        if getattr(args, "webtoon_ratio", None) is not None
        else 1.6,
        quality=getattr(args, "quality", None)
        if getattr(args, "quality", None) is not None
        else 92,
        lossless=bool(getattr(args, "lossless", False)),
        ereader_profile=getattr(args, "ereader", None),
    )

    play_books = bool(getattr(args, "play_books", False))
    output_format = getattr(args, "format", None) or default_format or "epub"
    max_size_mb = getattr(args, "max_size_mb", None)

    if play_books:
        if max_size_mb is None:
            max_size_mb = _PLAY_BOOKS_MAX_MB
        processing.max_dimension = min(
            processing.max_dimension or _PLAY_BOOKS_MAX_DIM, _PLAY_BOOKS_MAX_DIM
        )

    if output_format.lower() == "epub":
        processing.max_dimension = min(
            processing.max_dimension or _PLAY_BOOKS_MAX_DIM, _PLAY_BOOKS_MAX_DIM
        )

    return BundlerConfig(
        output_format=output_format,
        group_by=getattr(args, "group_by", None) or "auto",
        chapters_per_volume=getattr(args, "chapters_per_volume", None),
        max_size_mb=max_size_mb,
        start=getattr(args, "start", None),
        end=getattr(args, "end", None),
        output_dir=Path(args.output_dir) if getattr(args, "output_dir", None) else None,
        overwrite=bool(getattr(args, "overwrite", False)),
        play_books=play_books,
        url=getattr(args, "url", None),
        refresh_metadata=bool(getattr(args, "refresh_metadata", False)),
        offline=bool(getattr(args, "offline", False)),
        include_covers=not bool(getattr(args, "no_covers", False)),
        organize_volumes=bool(getattr(args, "organize_volumes", False)),
        processing=processing,
    )


def _list_chapter_images(folder: Path) -> list[Path]:
    """Lists image files in a folder, excluding covers and hidden files."""
    images = []
    for p in folder.iterdir():
        if not p.is_file() or p.name.startswith("."):
            continue
        if p.suffix.lower() not in IMAGE_FORMATS_FOR_PDF:
            continue
        if p.stem.lower().startswith("00 - copertina"):
            continue
        images.append(p)
    return sorted(images, key=lambda x: natural_sort_key(x.name))


def _find_local_cover(folder: Path) -> Path | None:
    """Finds a local cover image in a folder."""
    for p in folder.iterdir():
        if p.is_file() and p.stem.lower().startswith("00 - copertina"):
            return p
    return None


def _extract_ordinal_from_name(name: str, fallback: int) -> int:
    """Extracts the first integer found in a string."""
    match = re.search(r"\d+", name)
    return int(match.group()) if match else fallback


def _discover_nested_volumes(subdirs: list[Path]) -> list[ChapterSource]:
    """Discover chapters inside Volume/Chapter nested folders."""
    chapters: list[ChapterSource] = []
    seq = 0
    for vol_dir in subdirs:
        vol_subdirs = sorted(
            (d for d in vol_dir.iterdir() if d.is_dir() and not d.name.startswith(".")),
            key=lambda item: natural_sort_key(item.name),
        )
        if not vol_subdirs:
            images = _list_chapter_images(vol_dir)
            if images:
                seq += 1
                chapters.append(
                    ChapterSource(
                        index=seq, name=vol_dir.name, path=vol_dir, images=images
                    )
                )
            continue
        for ch_dir in vol_subdirs:
            images = _list_chapter_images(ch_dir)
            if images:
                seq += 1
                chapters.append(
                    ChapterSource(
                        index=seq,
                        name=ch_dir.name,
                        path=ch_dir,
                        volume_name=vol_dir.name,
                        images=images,
                    )
                )
    return chapters


def _discover_flat_chapters(subdirs: list[Path]) -> list[ChapterSource]:
    """Discover chapters in a flat directory structure."""
    extracted = [
        idx for d in subdirs if (idx := _extract_ordinal_from_name(d.name, 0)) > 0
    ]
    use_sequential = not extracted or len(set(extracted)) != len(extracted)
    chapters: list[ChapterSource] = []
    seq = 0
    for ch_dir in subdirs:
        images = _list_chapter_images(ch_dir)
        if not images:
            continue
        seq += 1
        index = seq if use_sequential else _extract_ordinal_from_name(ch_dir.name, seq)
        chapters.append(
            ChapterSource(index=index, name=ch_dir.name, path=ch_dir, images=images)
        )
    return chapters


def discover_chapters(manga_dir: Path) -> tuple[list[ChapterSource], bool]:
    """Discover chapter directories and their images within a manga directory."""
    subdirs = sorted(
        (d for d in manga_dir.iterdir() if d.is_dir() and not d.name.startswith(".")),
        key=lambda item: natural_sort_key(item.name),
    )
    has_local_volumes = any(
        any(c.is_dir() and not c.name.startswith(".") for c in d.iterdir())
        for d in subdirs
    )
    chapters = (
        _discover_nested_volumes(subdirs)
        if has_local_volumes
        else _discover_flat_chapters(subdirs)
    )
    return chapters, has_local_volumes


def _filter_chapters_range(
    chapters: list[ChapterSource], start: int | None, end: int | None
) -> list[ChapterSource]:
    """Filters chapters based on start and end indices."""
    return [
        ch
        for ch in chapters
        if (start is None or ch.index >= start) and (end is None or ch.index <= end)
    ]


def _resolve_cover_path(manga_dir: Path, cover_rel: str | None) -> Path | None:
    """Resolves a relative cover path to an absolute path."""
    if not cover_rel:
        return None
    p = manga_dir / cover_rel
    return p if p.exists() else None


def _plan_chapter_chunks(
    filtered: list[ChapterSource], chunk_size: int
) -> list[BundlePlan]:
    """Group chapters into fixed-size chunks."""
    return [
        BundlePlan(
            name=f"Cap. {chunk[0].index:02d}-{chunk[-1].index:02d}",
            volume_number=(i // chunk_size) + 1,
            chapters=chunk,
        )
        for i in range(0, len(filtered), chunk_size)
        for chunk in [filtered[i : i + chunk_size]]
    ]


def _make_local_volume_plan(
    manga_dir: Path,
    vol_name: str | None,
    chapters: list[ChapterSource],
    include_covers: bool,
) -> BundlePlan:
    """Create a BundlePlan for a local volume folder."""
    vol_num_match = re.search(r"\d+", vol_name or "")
    vol_num = int(vol_num_match.group()) if vol_num_match else None
    cover_path = (
        _find_local_cover(manga_dir / vol_name) if include_covers and vol_name else None
    )
    return BundlePlan(
        name=vol_name or "Volume",
        volume_number=vol_num,
        chapters=chapters,
        cover_path=cover_path,
    )


def _plan_local_volumes(
    manga_dir: Path, filtered: list[ChapterSource], include_covers: bool
) -> list[BundlePlan]:
    """Group chapters by their local volume directory name."""
    groups: dict[str | None, list[ChapterSource]] = {}
    for ch in filtered:
        groups.setdefault(ch.volume_name, []).append(ch)
    return [
        _make_local_volume_plan(manga_dir, vol_name, chs, include_covers)
        for vol_name, chs in groups.items()
    ]


def _plan_metadata_volumes(
    manga_dir: Path,
    filtered: list[ChapterSource],
    metadata: MangaMetadata,
    include_covers: bool,
) -> list[BundlePlan]:
    """Group chapters using official volume mapping from MangaMetadata."""
    by_idx = {ch.index: ch for ch in filtered}
    assigned: set[int] = set()
    plans: list[BundlePlan] = []

    for vol in metadata.volumes:
        matched: list[ChapterSource] = []
        for ch_meta in vol.chapters:
            ch = by_idx.get(ch_meta.index)
            if ch is None:
                continue
            if ch_meta.title:
                ch.name = ch_meta.title
            matched.append(ch)
            assigned.add(ch_meta.index)
        if matched:
            cover = (
                _resolve_cover_path(manga_dir, vol.cover_file)
                if include_covers
                else None
            )
            plans.append(
                BundlePlan(
                    name=vol.name,
                    volume_number=vol.number,
                    chapters=matched,
                    cover_path=cover,
                )
            )

    extras = [ch for ch in filtered if ch.index not in assigned]
    if extras:
        uncollected = {uc.index: uc.title for uc in metadata.uncollected_chapters}
        for ch in extras:
            if uncollected.get(ch.index):
                ch.name = uncollected[ch.index]
        plans.append(
            BundlePlan(name="Capitoli Extra", volume_number=None, chapters=extras)
        )
    return plans


def build_bundle_plans(
    manga_dir: Path,
    chapters: list[ChapterSource],
    has_local_volumes: bool,
    metadata: MangaMetadata | None,
    config: BundlerConfig,
) -> list[BundlePlan]:
    """Build a list of BundlePlans based on configuration and chapters."""
    filtered = _filter_chapters_range(chapters, config.start, config.end)
    if not filtered:
        return []

    mode = config.group_by
    if mode == "auto":
        if has_local_volumes or (metadata and metadata.volumes):
            mode = "volume"
        elif config.chapters_per_volume:
            mode = "chapters"
        else:
            mode = "single"

    if mode == "chapter":
        plans = [
            BundlePlan(name=ch.name, volume_number=None, chapters=[ch])
            for ch in filtered
        ]
    elif mode == "single":
        is_filtered = config.start is not None or config.end is not None
        name = (
            f"Cap. {filtered[0].index}-{filtered[-1].index}"
            if is_filtered
            else "Completo"
        )
        cover = _find_local_cover(manga_dir) if config.include_covers else None
        plans = [
            BundlePlan(
                name=name, volume_number=None, chapters=filtered, cover_path=cover
            )
        ]
    elif mode == "chapters":
        plans = _plan_chapter_chunks(filtered, config.chapters_per_volume or 10)
    elif has_local_volumes:
        plans = _plan_local_volumes(manga_dir, filtered, config.include_covers)
    elif metadata and metadata.volumes:
        plans = _plan_metadata_volumes(
            manga_dir, filtered, metadata, config.include_covers
        )
    else:
        logger.info("No volumes found; falling back to fixed chapter chunks.")
        plans = _plan_chapter_chunks(filtered, config.chapters_per_volume or 10)
    return plans


def _format_part_filename(
    series: str,
    bundle_name: str,
    ext: str,
    *,
    part_index: int | None = None,
    chapters_range: str | None = None,
) -> str:
    """Formats the output filename for a bundle or part of a bundle."""
    base = sanitize_filename(f"{series} - {bundle_name}")
    if part_index is not None:
        base += f" (Parte {part_index})"
        if chapters_range:
            base += f" [{chapters_range}]"
    return f"{base}.{ext}"


def _chapters_range_label(chapters: list[ChapterSource]) -> str:
    """Generates a label representing the range of chapters."""
    if not chapters:
        return ""
    if len(chapters) == 1:
        return f"Cap. {chapters[0].index}"
    return f"Cap. {chapters[0].index}-{chapters[-1].index}"


def _process_chapter_pages(
    chapter: ChapterSource,
    layout: str,
    direction: str,
    processing: ProcessingOptions,
) -> list[ProcessedPage]:
    """Processes all pages of a chapter into a list of ProcessedPage objects."""
    if layout == "webtoon":
        return list(iter_webtoon_pages(chapter.images, processing))
    return list(iter_manga_pages(chapter.images, processing, direction))


def _iter_chapter_pages(
    chapter: ChapterSource,
    layout: str,
    direction: str,
    processing: ProcessingOptions,
) -> Iterator[ProcessedPage]:
    """Streams pages of a chapter one by one."""
    if layout == "webtoon":
        yield from iter_webtoon_pages(chapter.images, processing)
    else:
        yield from iter_manga_pages(chapter.images, processing, direction)


def _create_bundler_progress() -> Progress:
    """Creates a customized Progress instance for bundling operations."""
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
        TextColumn("•"),
        TimeElapsedColumn(),
        TextColumn("ETA"),
        TimeRemainingColumn(),
    )


@dataclass
class _WriteContext:  # pylint: disable=too-many-instance-attributes
    """Shared context passed to bundle writers."""

    series_name: str
    output_dir: Path
    layout: str
    direction: str
    metadata: MangaMetadata | None
    config: BundlerConfig
    progress: Progress
    task_id: int

    def make_bundle_metadata(self, plan: BundlePlan) -> BundleMetadata:
        """Build BundleMetadata for a plan."""
        return BundleMetadata(
            title=f"{self.series_name} - {plan.name}",
            series=self.series_name,
            volume_number=plan.volume_number,
            author=self.metadata.author if self.metadata else "",
            artist=self.metadata.artist if self.metadata else "",
            language="it",
            reading_direction=self.direction,
            is_webtoon=(self.layout == "webtoon"),
        )


def _attach_cover(
    packager: BasePackager, plan: BundlePlan, processing: ProcessingOptions
) -> None:
    """Attach the plan's cover image to a packager if available."""
    if plan.cover_path and plan.cover_path.exists():
        cover_page = process_cover_image(plan.cover_path, processing)
        if cover_page:
            packager.set_cover(cover_page)


def _write_bundle_unlimited(
    plan: BundlePlan, ctx: _WriteContext
) -> tuple[list[Path], list[Path]]:
    """Write a bundle without size constraints."""
    ext = ctx.config.output_format.lower()
    target = ctx.output_dir / _format_part_filename(ctx.series_name, plan.name, ext)
    if target.exists() and not ctx.config.overwrite:
        logger.info("Skipping existing file: %s", target.name)
        ctx.progress.advance(ctx.task_id, advance=len(plan.chapters))
        return [], [target]

    packager = create_packager(
        ctx.config.output_format, target, ctx.make_bundle_metadata(plan)
    )
    total_pages = 0
    try:
        with packager:
            _attach_cover(packager, plan, ctx.config.processing)
            for ch in plan.chapters:
                desc = f"[cyan]{ctx.series_name} · {plan.name} · {ch.name}[/cyan]"
                ctx.progress.update(ctx.task_id, description=desc)
                packager.add_chapter(ch.name)
                for page in _iter_chapter_pages(
                    ch, ctx.layout, ctx.direction, ctx.config.processing
                ):
                    packager.add_page(page)
                    total_pages += 1
                ctx.progress.advance(ctx.task_id, 1)
            if total_pages == 0:
                packager.abort()
                return [], []
            packager.finalize()
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            logger.warning("Bundling interrupted by user")
        else:
            logger.exception("Error writing bundle %s", plan.name)
        raise
    return [target], []


class _ChunkWriter:  # pylint: disable=too-many-instance-attributes
    """Manage chunked bundle writing with immediate part publishing."""

    def __init__(self, plan: BundlePlan, ctx: _WriteContext) -> None:
        self.plan = plan
        self.ctx = ctx
        self.ext = ctx.config.output_format.lower()
        self.max_bytes = int(
            (ctx.config.max_size_mb or 0) * 1024 * 1024 * _SIZE_SAFETY_FACTOR
        )
        self.bundle_meta = ctx.make_bundle_metadata(plan)
        self.published: list[Path] = []
        self.temps: list[Path] = []
        self.part_num = 1
        self.has_split = False
        self.pid = os.getpid()
        self.current: BasePackager | None = None
        self.current_chapters: list[ChapterSource] = []

    def _open_packager(self) -> BasePackager:
        """Create a new temp packager and attach the plan cover."""
        tmp = self.ctx.output_dir / f".__tmp_{self.pid}_{self.part_num}.{self.ext}"
        self.temps.append(tmp)
        pkg = create_packager(self.ctx.config.output_format, tmp, self.bundle_meta)
        _attach_cover(pkg, self.plan, self.ctx.config.processing)
        return pkg

    def _publish(
        self,
        packager: BasePackager,
        chs: list[ChapterSource],
        *,
        labeled: bool,
    ) -> None:
        """Finalize a packager and move it atomically to its final visible name."""
        packager.finalize()
        if self.has_split or labeled:
            name = _format_part_filename(
                self.ctx.series_name,
                self.plan.name,
                self.ext,
                part_index=self.part_num,
                chapters_range=_chapters_range_label(chs),
            )
        else:
            name = _format_part_filename(self.ctx.series_name, self.plan.name, self.ext)
        final_path = self.ctx.output_dir / name
        packager.output_path.replace(final_path)
        self.published.append(final_path)
        self.part_num += 1

    def flush_current(self, *, labeled: bool) -> None:
        """Publish the active packager if it contains chapters."""
        if self.current is not None and self.current_chapters:
            self._publish(self.current, self.current_chapters, labeled=labeled)
            self.current = None
            self.current_chapters = []

    def write_overflow_chapter(
        self, ch: ChapterSource, pages: list[ProcessedPage]
    ) -> None:
        """Split a single chapter exceeding max_bytes across multiple parts."""
        self.has_split = True
        self.flush_current(labeled=True)
        sub_pages: list[ProcessedPage] = []
        sub_bytes = 0
        for page in pages:
            if sub_pages and sub_bytes + len(page.data) + 1024 > self.max_bytes:
                self._emit_subpart(ch, sub_pages)
                sub_pages = []
                sub_bytes = 0
            sub_pages.append(page)
            sub_bytes += len(page.data) + 1024
        if sub_pages:
            self._emit_subpart(ch, sub_pages)

    def _emit_subpart(self, ch: ChapterSource, pages: list[ProcessedPage]) -> None:
        """Write and immediately publish one page-boundary sub-part."""
        pkg = self._open_packager()
        with pkg:
            pkg.add_chapter(ch.name)
            for page in pages:
                pkg.add_page(page)
        self._publish(pkg, [ch], labeled=True)

    def add_chapter(self, ch: ChapterSource, pages: list[ProcessedPage]) -> None:
        """Append a chapter's pages, splitting cleanly when exceeding max_bytes."""
        chapter_bytes = sum(len(p.data) + 1024 for p in pages)
        if (
            self.current is not None
            and self.current_chapters
            and self.current.estimate_size() + chapter_bytes > self.max_bytes
        ):
            self.has_split = True
            self.flush_current(labeled=True)
        if chapter_bytes > self.max_bytes:
            self.write_overflow_chapter(ch, pages)
            return
        if self.current is None:
            self.current = self._open_packager()
        self.current.add_chapter(ch.name)
        for page in pages:
            self.current.add_page(page)
        self.current_chapters.append(ch)

    def cleanup(self) -> None:
        """Abort any open packager and unlink incomplete files."""
        if self.current is not None:
            self.current.abort()
        for path in self.temps + self.published:
            path.unlink(missing_ok=True)


def _find_existing_chunked(plan: BundlePlan, ctx: _WriteContext) -> Path | None:
    """Return an existing output file if this plan was already bundled."""
    ext = ctx.config.output_format.lower()
    single = ctx.output_dir / _format_part_filename(ctx.series_name, plan.name, ext)
    if single.exists():
        return single
    prefix = sanitize_filename(f"{ctx.series_name} - {plan.name}") + " (Parte 1) "
    return next(
        (
            p
            for p in ctx.output_dir.iterdir()
            if p.is_file() and p.name.startswith(prefix) and p.name.endswith(f".{ext}")
        ),
        None,
    )


def _write_bundle_chunked(
    plan: BundlePlan, ctx: _WriteContext
) -> tuple[list[Path], list[Path]]:
    """Write a bundle with size constraints, publishing each part immediately."""
    if not ctx.config.overwrite:
        existing = _find_existing_chunked(plan, ctx)
        if existing is not None:
            logger.info("Skipping existing output: %s", existing.name)
            ctx.progress.advance(ctx.task_id, advance=len(plan.chapters))
            return [], [existing]

    writer = _ChunkWriter(plan, ctx)
    try:
        for ch in plan.chapters:
            label = f" [parte {writer.part_num}]" if writer.has_split else ""
            desc = f"[cyan]{ctx.series_name} · {plan.name}{label} · {ch.name}[/cyan]"
            ctx.progress.update(ctx.task_id, description=desc)
            pages = _process_chapter_pages(
                ch, ctx.layout, ctx.direction, ctx.config.processing
            )
            if pages:
                writer.add_chapter(ch, pages)
            ctx.progress.advance(ctx.task_id, 1)
        writer.flush_current(labeled=writer.has_split)
    except BaseException as exc:
        writer.cleanup()
        if isinstance(exc, KeyboardInterrupt):
            logger.warning("Bundling interrupted by user for %s", plan.name)
        else:
            logger.exception("Error writing chunked bundle %s", plan.name)
        raise
    return writer.published, []


def _execute_plans(plans: list[BundlePlan], ctx: _WriteContext) -> BundleResult:
    """Run all bundle plans using the provided progress context."""
    created_files: list[Path] = []
    skipped_files: list[Path] = []
    for plan in plans:
        writer = (
            _write_bundle_chunked
            if ctx.config.max_size_mb is not None
            else _write_bundle_unlimited
        )
        created, skipped = writer(plan, ctx)
        created_files.extend(created)
        skipped_files.extend(skipped)
    return BundleResult(
        created_files=created_files,
        skipped_files=skipped_files,
        layout=ctx.layout,
        direction=ctx.direction,
    )


def _copy_volume_cover(manga_dir: Path, vol_dir: Path, cover_rel: str | None) -> None:
    """Copy a cached volume cover as 00 - Copertina.<ext> atomically."""
    src = _resolve_cover_path(manga_dir, cover_rel)
    if src is None or _find_local_cover(vol_dir) is not None:
        return
    dest = vol_dir / f"00 - Copertina{src.suffix.lower()}"
    part = dest.with_name(f"{dest.name}.part")
    try:
        part.write_bytes(src.read_bytes())
        part.replace(dest)
    except OSError:
        part.unlink(missing_ok=True)
        raise


def _move_chapters_into_dir(chapters: list[ChapterSource], target_dir: Path) -> int:
    """Move chapter folders into target_dir without overwriting existing ones."""
    target_dir.mkdir(exist_ok=True)
    moved = 0
    for ch in chapters:
        dest = target_dir / ch.path.name
        if dest.exists():
            logger.warning("Skipping move; destination already exists: %s", dest)
            continue
        ch.path.replace(dest)
        moved += 1
    return moved


def organize_chapters_into_volumes(
    manga_dir: Path, metadata: MangaMetadata | None
) -> int:
    """Reorganize flat chapter folders into Volume subfolders using metadata."""
    if metadata is None or not metadata.volumes:
        logger.warning("No volume metadata available to organize %s.", manga_dir.name)
        return 0

    chapters, has_local_volumes = discover_chapters(manga_dir)
    if has_local_volumes:
        logger.info("%s is already organized into volume folders.", manga_dir.name)
        return 0

    by_idx = {ch.index: ch for ch in chapters}
    assigned: set[int] = set()
    moved = 0

    for vol in metadata.volumes:
        matched = [by_idx[cm.index] for cm in vol.chapters if cm.index in by_idx]
        if not matched:
            continue
        vol_dir = manga_dir / sanitize_filename(vol.name)
        moved += _move_chapters_into_dir(matched, vol_dir)
        assigned.update(ch.index for ch in matched)
        _copy_volume_cover(manga_dir, vol_dir, vol.cover_file)

    extras = [ch for ch in chapters if ch.index not in assigned]
    if moved > 0 and extras:
        moved += _move_chapters_into_dir(extras, manga_dir / "Capitoli Extra")

    logger.info("Organized %d chapters into volume folders in %s", moved, manga_dir)
    return moved


def bundle_manga(
    manga_dir: Path, config: BundlerConfig, *, progress: Progress | None = None
) -> BundleResult:
    """Bundle a manga directory into EPUB, PDF, or CBZ files."""
    if not manga_dir.is_dir():
        msg = f"Manga directory does not exist: {manga_dir}"
        raise ValueError(msg)

    if progress is None:
        with Console().status(
            f"[cyan]Loading metadata and covers for {manga_dir.name}...[/cyan]"
        ):
            metadata = ensure_metadata(
                manga_dir,
                url=config.url,
                refresh=config.refresh_metadata,
                offline=config.offline,
                download_covers=config.include_covers,
            )
    else:
        metadata = ensure_metadata(
            manga_dir,
            url=config.url,
            refresh=config.refresh_metadata,
            offline=config.offline,
            download_covers=config.include_covers,
        )
    if config.organize_volumes:
        organize_chapters_into_volumes(manga_dir, metadata)
    chapters, has_local_volumes = discover_chapters(manga_dir)
    if not chapters:
        logger.warning("No chapters found in %s", manga_dir)
        return BundleResult()

    layout, direction = detect_layout_and_direction(
        [ch.images for ch in chapters], metadata, config.processing
    )
    plans = build_bundle_plans(manga_dir, chapters, has_local_volumes, metadata, config)
    if not plans:
        logger.warning("No bundle plans generated")
        return BundleResult(layout=layout, direction=direction)

    output_dir = config.output_dir or manga_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    series_name = metadata.title if (metadata and metadata.title) else manga_dir.name
    total_chapters = sum(len(plan.chapters) for plan in plans)

    def _run_with(prog: Progress) -> BundleResult:
        task_id = prog.add_task("[cyan]Bundling...", total=total_chapters)
        ctx = _WriteContext(
            series_name=series_name,
            output_dir=output_dir,
            layout=layout,
            direction=direction,
            metadata=metadata,
            config=config,
            progress=prog,
            task_id=task_id,
        )
        return _execute_plans(plans, ctx)

    if progress is None:
        with _create_bundler_progress() as prog:
            return _run_with(prog)
    return _run_with(progress)
