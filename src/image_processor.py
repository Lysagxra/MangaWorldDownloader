"""Image processing module for Manga and Webtoon bundling.

Pure-Pillow implementation with O(1)-memory streaming iterators.
No numpy or opencv dependencies.
"""

from __future__ import annotations

import io
import logging
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from PIL import Image, ImageChops, ImageOps, UnidentifiedImageError

from .metadata_utils import MangaMetadata

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EReaderProfile:
    """Configuration profile for e-reader optimization."""

    name: str
    max_width: int
    max_height: int
    grayscale: bool
    quality: int
    trim_margins: bool


EREADER_PROFILES: dict[str, EReaderProfile] = {
    "generic": EReaderProfile("generic", 1264, 1680, True, 85, True),
    "kindle": EReaderProfile("kindle", 1236, 1648, True, 85, True),
    "kobo": EReaderProfile("kobo", 1264, 1680, True, 85, True),
    "color": EReaderProfile("color", 1264, 1680, False, 88, True),
}


@dataclass
class ProcessingOptions:  # pylint: disable=too-many-instance-attributes
    """Options controlling image processing behavior."""

    layout: str = "auto"
    spread_mode: str = "auto"
    direction: str = "auto"
    webtoon_ratio: float = 1.6
    webtoon_min_ratio: float = 0.70
    webtoon_max_ratio: float = 2.75
    quality: int = 92
    lossless: bool = False
    max_dimension: int | None = None
    ereader_profile: str | None = None


@dataclass
class ProcessedPage:
    """Result of processing a single image page."""

    width: int
    height: int
    media_type: str
    color_space: str
    data: bytes
    extension: str
    source_path: Path | None = None


def detect_layout_and_direction(
    chapter_image_lists: list[list[Path]],
    metadata: MangaMetadata | None,
    options: ProcessingOptions,
) -> tuple[str, str]:
    """Detect layout and reading direction from sampled images.

    Args:
        chapter_image_lists: List of lists of image paths per chapter.
        metadata: Optional manga metadata.
        options: Processing options.

    Returns:
        Tuple of (layout, direction).

    """
    all_paths = [p for lst in chapter_image_lists for p in lst]
    if not all_paths:
        return ("manga", "rtl")

    indices = (
        [int(i * (len(all_paths) - 1) / 39) for i in range(40)]
        if len(all_paths) > 40
        else list(range(len(all_paths)))
    )

    tall_count = 0
    valid_count = 0

    for idx in indices:
        path = all_paths[idx]
        try:
            with Image.open(path) as img:
                w, h = img.size
                if w > 0 and (h / w) >= 2.2:
                    tall_count += 1
                valid_count += 1
        except (OSError, UnidentifiedImageError):
            continue

    tall_ratio = tall_count / valid_count if valid_count else 0.0

    # Determine layout
    if options.layout != "auto":
        layout = options.layout
    elif tall_ratio >= 0.30 or (
        metadata and metadata.manga_type.strip().lower() in {"manhwa", "webtoon"}
    ):
        layout = "webtoon"
    else:
        layout = "manga"

    # Determine direction
    if options.direction != "auto":
        direction = options.direction
    elif layout == "webtoon":
        direction = "ltr"
    elif metadata and metadata.reading_direction in {"rtl", "ltr"}:
        direction = metadata.reading_direction
    else:
        direction = "rtl"

    return (layout, direction)


def _exif_orientation(img: Image.Image) -> int:
    """Safely read EXIF orientation tag.

    Args:
        img: PIL image object.

    Returns:
        Orientation value (1-8), defaulting to 1 on errors.

    """
    try:
        exif = img.getexif()
        return int(exif.get(274, 1))
    except (AttributeError, TypeError, ValueError, OSError):
        return 1


def _is_palette_grayscale(img: Image.Image) -> bool:
    """Check if a palette image is effectively grayscale.

    Args:
        img: PIL image in mode 'P'.

    Returns:
        True if all used palette entries are grayscale.

    """
    if img.mode != "P":
        return False

    palette = img.getpalette()
    if not palette:
        return False

    colors = img.getcolors(maxcolors=256)
    if colors is None:
        return False

    for _, idx in colors:
        slice_start = idx * 3
        slice_end = slice_start + 3
        if slice_end > len(palette):
            return False
        r, g, b = palette[slice_start:slice_end]
        if r != g or g != b:
            return False

    return True


def _composite_on_white(img: Image.Image) -> Image.Image:
    """Composite an image with alpha onto a white background."""
    if img.mode == "LA":
        la = img.convert("LA")
        background = Image.new("L", la.size, 255)
        background.paste(la, mask=la.split()[1])
        return background
    rgba = img.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.split()[3])
    return background


def _normalize_image(img: Image.Image) -> Image.Image:
    """Normalize image to RGB or L mode with proper EXIF handling."""
    if _exif_orientation(img) != 1:
        img = ImageOps.exif_transpose(img)

    if img.mode == "P":
        if "transparency" in img.info:
            return _composite_on_white(img)
        return img.convert("L" if _is_palette_grayscale(img) else "RGB")

    if img.mode in ("RGBA", "LA", "PA"):
        return _composite_on_white(img)

    if img.mode in ("RGB", "L"):
        return img

    return img.convert("RGB")


def _can_passthrough_jpeg(
    img: Image.Image,
    options: ProcessingOptions,
    *,
    is_spread_transformed: bool,
) -> bool:
    """Check if image can be passed through without re-encoding.

    Args:
        img: PIL image object.
        options: Processing options.
        is_spread_transformed: Whether the image was transformed for spread handling.

    Returns:
        True if passthrough is safe and beneficial.

    """
    return (
        img.format == "JPEG"
        and img.mode in ("RGB", "L")
        and _exif_orientation(img) == 1
        and not is_spread_transformed
        and options.ereader_profile is None
        and not options.lossless
        and (options.max_dimension is None or max(img.size) <= options.max_dimension)
    )


def _expand_and_guard_bbox(
    img: Image.Image, bbox: tuple[int, int, int, int], padding: int
) -> Image.Image:
    """Expand bounding box by padding and guard against over-trimming."""
    w, h = img.size
    left = max(0, bbox[0] - padding)
    top = max(0, bbox[1] - padding)
    right = min(w, bbox[2] + padding)
    bottom = min(h, bbox[3] + padding)
    if (right - left) * (bottom - top) < 0.55 * (w * h):
        return img
    return img.crop((left, top, right, bottom))


def _trim_uniform_margins(
    img: Image.Image,
    *,
    tolerance: int = 12,
    padding: int = 4,
) -> Image.Image:
    """Trim uniform margins from an image."""
    w, h = img.size
    corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
    samples = [
        sum(px[:3]) // len(px[:3]) if isinstance(px, tuple) else int(px)
        for px in (img.getpixel(pt) for pt in corners)
    ]
    gray = img.convert("L")
    diff = ImageChops.difference(gray, Image.new("L", gray.size, int(median(samples))))
    bbox = diff.point(lambda p: 255 if p > tolerance else 0).getbbox()
    if bbox is None:
        return img
    return _expand_and_guard_bbox(img, bbox, padding)


def apply_ereader_filter(img: Image.Image, profile: EReaderProfile) -> Image.Image:
    """Apply e-reader specific optimizations to an image.

    Args:
        img: Input PIL image.
        profile: E-reader profile configuration.

    Returns:
        Optimized image for the target e-reader.

    """
    if profile.trim_margins:
        img = _trim_uniform_margins(img)

    # Downscale only (never upscale)
    if img.width > profile.max_width or img.height > profile.max_height:
        img = img.copy()
        img.thumbnail((profile.max_width, profile.max_height), Image.Resampling.LANCZOS)

    if profile.grayscale:
        img = img.convert("L")
        img = ImageOps.autocontrast(img, cutoff=0.5)

    return img


def _encode_image(
    img: Image.Image,
    options: ProcessingOptions,
    *,
    source_path: Path | None = None,
) -> ProcessedPage:
    """Encode an image to bytes according to processing options.

    Args:
        img: Input PIL image (should be normalized).
        options: Processing options.
        source_path: Optional original file path for reference.

    Returns:
        ProcessedPage with encoded data.

    """
    # Ensure normalized
    if img.mode not in ("RGB", "L"):
        img = _normalize_image(img)

    eff_quality = options.quality

    # Apply e-reader profile if specified
    if options.ereader_profile:
        profile = EREADER_PROFILES.get(options.ereader_profile.lower())
        if profile is not None:
            img = apply_ereader_filter(img, profile)
            eff_quality = profile.quality

    # Apply max dimension constraint
    if options.max_dimension is not None and max(img.size) > options.max_dimension:
        img = img.copy()
        img.thumbnail(
            (options.max_dimension, options.max_dimension), Image.Resampling.LANCZOS
        )

    color_space = "L" if img.mode == "L" else "RGB"
    w, h = img.size

    if options.lossless:
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return ProcessedPage(
            width=w,
            height=h,
            media_type="image/png",
            color_space=color_space,
            data=buf.getvalue(),
            extension=".png",
            source_path=source_path,
        )

    # JPEG encoding
    save_kwargs: dict[str, object] = {
        "format": "JPEG",
        "quality": max(1, min(100, eff_quality)),
        "optimize": True,
    }

    if color_space == "RGB" and eff_quality >= 90:
        save_kwargs["subsampling"] = 0

    buf = io.BytesIO()
    img.save(buf, **save_kwargs)

    return ProcessedPage(
        width=w,
        height=h,
        media_type="image/jpeg",
        color_space=color_space,
        data=buf.getvalue(),
        extension=".jpg",
        source_path=source_path,
    )


def _make_passthrough_page(path: Path, img: Image.Image) -> ProcessedPage:
    """Create a passthrough page from raw file bytes.

    Args:
        path: Original image file path.
        img: PIL image object (for size/mode info).

    Returns:
        ProcessedPage with original file data.

    """
    raw = path.read_bytes()
    return ProcessedPage(
        width=img.width,
        height=img.height,
        media_type="image/jpeg",
        color_space="L" if img.mode == "L" else "RGB",
        data=raw,
        extension=".jpg",
        source_path=path,
    )


def _iter_spread_pages(
    norm: Image.Image,
    spread_mode: str,
    direction: str,
    options: ProcessingOptions,
    source_path: Path,
) -> Iterator[ProcessedPage]:
    """Yield transformed pages for a double-page horizontal spread."""
    if spread_mode in ("rotate", "both"):
        rotated = norm.transpose(Image.Transpose.ROTATE_270)
        yield _encode_image(rotated, options, source_path=source_path)
    if spread_mode in ("split", "both"):
        nw, nh = norm.size
        mid = nw // 2
        left = norm.crop((0, 0, mid, nh))
        right = norm.crop((mid, 0, nw, nh))
        halves = (right, left) if direction == "rtl" else (left, right)
        for half in halves:
            yield _encode_image(half, options, source_path=source_path)


def iter_manga_pages(
    image_paths: list[Path],
    options: ProcessingOptions,
    direction: str,
) -> Iterator[ProcessedPage]:
    """Iterate over manga pages with spread handling."""
    spread_mode = "split" if options.spread_mode == "auto" else options.spread_mode

    for path in image_paths:
        try:
            with Image.open(path) as img:
                w, h = img.size
                if _exif_orientation(img) in (5, 6, 7, 8):
                    w, h = h, w
                is_spread = h > 0 and (w / h) > 1.05
                if not is_spread or spread_mode == "keep":
                    if _can_passthrough_jpeg(img, options, is_spread_transformed=False):
                        yield _make_passthrough_page(path, img)
                    else:
                        yield _encode_image(
                            _normalize_image(img), options, source_path=path
                        )
                    continue
                norm = _normalize_image(img)
                yield from _iter_spread_pages(
                    norm, spread_mode, direction, options, path
                )
        except (OSError, UnidentifiedImageError) as exc:
            logger.warning("Failed to process image %s: %s", path, exc)


def _determine_canonical_width(image_paths: list[Path]) -> int:
    """Determine the most common width among images.

    Args:
        image_paths: List of image file paths.

    Returns:
        Canonical width in pixels (default 720 if no readable images).

    """
    widths: list[int] = []
    for path in image_paths:
        try:
            with Image.open(path) as img:
                w = img.size[0]
                if w > 0:
                    widths.append(w)
        except (OSError, UnidentifiedImageError):
            continue

    if not widths:
        return 720

    counter = Counter(widths)
    most_common = counter.most_common()

    # If top frequencies tie, pick closest to median
    max_freq = most_common[0][1]
    candidates = [w for w, freq in most_common if freq == max_freq]

    if len(candidates) == 1:
        return candidates[0]

    med = median(widths)
    return min(candidates, key=lambda w: abs(w - med))


def _trim_excess_vertical_gutter(
    img: Image.Image,
    *,
    trigger_px: int = 160,
    keep_px: int = 48,
    range_threshold: int = 12,
) -> Image.Image:
    """Trim excess vertical gutter from top and bottom of an image.

    Args:
        img: Input PIL image.
        trigger_px: Threshold for considering a side as having excess gutter.
        keep_px: Pixels to preserve at the edge after trimming.
        range_threshold: Maximum allowed pixel value range for 'blank'.

    Returns:
        Cropped image with excess vertical gutters trimmed.

    """
    if img.height <= 0 or img.width <= 0:
        return img

    sample_w = min(64, img.width)
    preview = img.resize((sample_w, img.height), Image.Resampling.NEAREST).convert("L")
    raw = preview.tobytes()

    # Count top blank rows
    top_blank = 0
    for y in range(img.height):
        row = raw[y * sample_w : (y + 1) * sample_w]
        if (max(row) - min(row)) <= range_threshold:
            top_blank += 1
        else:
            break

    # Count bottom blank rows
    bot_blank = 0
    for y in range(img.height - 1, -1, -1):
        row = raw[y * sample_w : (y + 1) * sample_w]
        if (max(row) - min(row)) <= range_threshold:
            bot_blank += 1
        else:
            break

    crop_top = top_blank - keep_px if top_blank > trigger_px else 0
    crop_bot = (
        img.height - (bot_blank - keep_px) if bot_blank > trigger_px else img.height
    )

    if (crop_top > 0 or crop_bot < img.height) and (crop_bot - crop_top) >= 32:
        return img.crop((0, crop_top, img.width, crop_bot))

    return img


def _is_uniform_blank_slice(img: Image.Image, *, range_threshold: int = 10) -> bool:
    """Check if an image slice is essentially blank/uniform.

    Args:
        img: Input PIL image.
        range_threshold: Maximum allowed pixel value range for 'blank'.

    Returns:
        True if the image appears to be a uniform blank area.

    """
    preview = img.resize(
        (min(32, img.width), min(32, img.height)),
        Image.Resampling.NEAREST,
    ).convert("L")

    lo, hi = preview.getextrema()
    return (hi - lo) <= range_threshold


def _detect_gutter_bands(
    raw: bytes, sample_w: int, win_top: int, win_h: int
) -> list[tuple[int, int]]:
    """Detect contiguous uniform horizontal bands of height >= 8px."""
    bands: list[tuple[int, int]] = []
    start: int | None = None
    for ry in range(win_h):
        row = raw[ry * sample_w : (ry + 1) * sample_w]
        is_gutter = (max(row) - min(row)) <= 12
        if is_gutter and start is None:
            start = ry
        elif not is_gutter and start is not None:
            if ry - start >= 8:
                bands.append((win_top + start, win_top + ry))
            start = None
    if start is not None and win_h - start >= 8:
        bands.append((win_top + start, win_top + win_h))
    return bands


def _score_gutter_bands(
    bands: list[tuple[int, int]], h_min: int, h_target: int, h_max: int
) -> int | None:
    """Pick the best gutter midpoint overlapping [h_min, h_max]."""
    best_score = float("inf")
    best_y: int | None = None
    for bs, be in bands:
        ov_s, ov_e = max(bs, h_min), min(be, h_max)
        if ov_s >= ov_e:
            continue
        y_mid = (ov_s + ov_e) // 2
        score = abs(y_mid - h_target) - 0.35 * min(be - bs, 120)
        if score < best_score:
            best_score = score
            best_y = y_mid
    return best_y


def _find_min_energy_cut(
    raw: bytes, sample_w: int, win_top: int, bounds: tuple[int, int, int]
) -> int:
    """Fallback cut at the lowest-energy row when no gutter band exists."""
    h_min, h_target, h_max = bounds
    win_h = len(raw) // sample_w
    best_y = max(h_min, min(h_target, h_max))
    best_energy = float("inf")

    for y in range(max(h_min, int(h_target * 0.80)), h_max, 2):
        ry = y - win_top
        if not 0 <= ry < win_h:
            continue
        row = raw[ry * sample_w : (ry + 1) * sample_w]
        energy = float(sum(abs(a - b) for a, b in zip(row, row[1:], strict=False)))
        if ry > 0:
            prev = raw[(ry - 1) * sample_w : ry * sample_w]
            energy += 0.5 * sum(abs(a - b) for a, b in zip(row, prev, strict=False))
        if energy < best_energy or (
            energy == best_energy and abs(y - h_target) < abs(best_y - h_target)
        ):
            best_energy = energy
            best_y = y
    return best_y


def _find_best_webtoon_cut(
    buffer: Image.Image,
    h_min: int,
    h_target: int,
    h_max: int,
) -> int:
    """Find the optimal Y coordinate to cut a webtoon strip."""
    buf_h = buffer.height
    h_min = max(1, min(h_min, buf_h - 1))
    h_max = max(h_min, min(h_max, buf_h))
    win_top = max(0, h_min - 16)
    win_bot = min(buf_h, h_max + 16)
    win_h = win_bot - win_top
    if win_h <= 0:
        return max(h_min, min(h_target, h_max))

    sample_w = min(64, buffer.width)
    preview = (
        buffer.crop((0, win_top, buffer.width, win_bot))
        .resize((sample_w, win_h), Image.Resampling.BILINEAR)
        .convert("L")
    )
    raw = preview.tobytes()
    bands = _detect_gutter_bands(raw, sample_w, win_top, win_h)
    best_gutter = _score_gutter_bands(bands, h_min, h_target, h_max)
    if best_gutter is not None:
        return best_gutter
    return _find_min_energy_cut(raw, sample_w, win_top, (h_min, h_target, h_max))


def _append_vertical(
    top: Image.Image | None,
    bottom: Image.Image,
    width: int,
) -> Image.Image:
    """Append an image vertically below another.

    Args:
        top: Top image or None.
        bottom: Bottom image to append.
        width: Target canvas width.

    Returns:
        Combined image.

    """
    if top is None:
        return bottom

    canvas = Image.new("RGB", (width, top.height + bottom.height))
    canvas.paste(top, (0, 0))
    canvas.paste(bottom, (0, top.height))
    return canvas


def _compute_webtoon_bounds(
    canonical_w: int, options: ProcessingOptions
) -> tuple[int, int, int]:
    """Compute (h_min, h_target, h_max) for webtoon slicing."""
    h_target = max(200, round(canonical_w * options.webtoon_ratio))
    h_min = max(150, round(canonical_w * options.webtoon_min_ratio))
    h_max = max(h_target + 50, round(canonical_w * options.webtoon_max_ratio))
    if options.max_dimension is not None:
        h_max = min(h_max, options.max_dimension)
        h_target = min(h_target, h_max)
        h_min = min(h_min, max(1, h_max - 50))
    return h_min, h_target, h_max


def _emit_webtoon_slice(
    slc: Image.Image, options: ProcessingOptions
) -> Iterator[ProcessedPage]:
    """Trim excess blank edges and encode a non-blank webtoon slice."""
    if not _is_uniform_blank_slice(slc):
        yield _encode_image(_trim_excess_vertical_gutter(slc), options)


def _drain_webtoon_buffer(
    buffer: Image.Image | None,
    pending: Image.Image | None,
    threshold: int,
    bounds: tuple[int, int, int],
    options: ProcessingOptions,
) -> tuple[Image.Image | None, Image.Image | None, list[ProcessedPage]]:
    """Slice buffer while height >= threshold, returning updated state and pages."""
    h_min, h_target, h_max = bounds
    emitted: list[ProcessedPage] = []
    while buffer is not None and buffer.height >= threshold:
        y_cut = _find_best_webtoon_cut(buffer, h_min, h_target, h_max)
        slc = buffer.crop((0, 0, buffer.width, y_cut))
        buffer = (
            buffer.crop((0, y_cut, buffer.width, buffer.height))
            if y_cut < buffer.height
            else None
        )
        if not _is_uniform_blank_slice(slc):
            if pending is not None:
                emitted.extend(_emit_webtoon_slice(pending, options))
            pending = slc
    return buffer, pending, emitted


def _load_normalized_strip(path: Path, canonical_w: int) -> Image.Image | None:
    """Load, normalize to RGB, and resize a webtoon strip to canonical width."""
    try:
        with Image.open(path) as img:
            norm = _normalize_image(img).convert("RGB")
            if norm.width != canonical_w and norm.width > 0:
                new_h = max(1, round(norm.height * (canonical_w / norm.width)))
                norm = norm.resize((canonical_w, new_h), Image.Resampling.LANCZOS)
            return norm
    except (OSError, UnidentifiedImageError) as exc:
        logger.warning("Failed to process image %s: %s", path, exc)
        return None


def iter_webtoon_pages(
    image_paths: list[Path],
    options: ProcessingOptions,
) -> Iterator[ProcessedPage]:
    """Iterate over webtoon pages with smart gutter-aware slicing."""
    canonical_w = _determine_canonical_width(image_paths)
    bounds = _compute_webtoon_bounds(canonical_w, options)
    process_threshold = bounds[2] + int(0.35 * bounds[1])
    chunk_max_h = max(bounds[2] * 2, 1000)
    buffer: Image.Image | None = None
    pending: Image.Image | None = None

    for path in image_paths:
        norm = _load_normalized_strip(path, canonical_w)
        if norm is None:
            continue
        for y_off in range(0, norm.height, chunk_max_h):
            chunk = norm.crop(
                (0, y_off, canonical_w, min(norm.height, y_off + chunk_max_h))
            )
            buffer = _append_vertical(buffer, chunk, canonical_w)
            buffer, pending, ready = _drain_webtoon_buffer(
                buffer, pending, process_threshold, bounds, options
            )
            yield from ready

    buffer, pending, ready = _drain_webtoon_buffer(
        buffer, pending, bounds[2] + 1, bounds, options
    )
    yield from ready

    if buffer is not None and not _is_uniform_blank_slice(buffer):
        if (
            pending is not None
            and buffer.height < int(0.25 * bounds[1])
            and (pending.height + buffer.height) <= int(1.75 * bounds[1])
        ):
            pending = _append_vertical(pending, buffer, canonical_w)
        else:
            if pending is not None:
                yield from _emit_webtoon_slice(pending, options)
            pending = buffer

    if pending is not None:
        yield from _emit_webtoon_slice(pending, options)


def process_cover_image(
    cover_path: Path,
    options: ProcessingOptions,
) -> ProcessedPage | None:
    """Process a cover image.

    Args:
        cover_path: Path to the cover image file.
        options: Processing options.

    Returns:
        ProcessedPage or None if processing failed.

    """
    try:
        with Image.open(cover_path) as img:
            if _can_passthrough_jpeg(img, options, is_spread_transformed=False):
                return _make_passthrough_page(cover_path, img)
            return _encode_image(_normalize_image(img), options, source_path=cover_path)

    except (OSError, UnidentifiedImageError) as exc:
        logger.warning("Failed to process cover image %s: %s", cover_path, exc)
        return None
