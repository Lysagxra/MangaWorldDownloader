"""Extract, search, cache, and load MangaWorld metadata."""

from __future__ import annotations

import json
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup, Tag
from rich.console import Console
from rich.prompt import Prompt

from .config import COOKIE_REGEX, FETCH_HEADERS, HEADERS, LINK_REGEX, TIMEOUT
from .crawler_utils import extract_volume_number

logger = logging.getLogger(__name__)

MANGAWORLD_BASE_URL = "https://www.mangaworld.me"
METADATA_FILENAME = "metadata.json"
COVERS_DIRNAME = ".covers"
METADATA_SCHEMA_VERSION = 1

_MANGA_URL_RE = re.compile(r"/manga/(\d+)/([^/?#]+)")
_DATE_SUFFIX_RE = re.compile(r"\s+\d{1,2}\s+[A-Za-zÀ-ÿ]+\s+\d{4}\s*$")


@dataclass
class ChapterMeta:
    """Metadata for a single chapter."""

    index: int
    title: str
    url: str
    folder: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize chapter metadata to a dictionary."""
        return {
            "index": self.index,
            "title": self.title,
            "url": self.url,
            "folder": self.folder,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> ChapterMeta:
        """Deserialize chapter metadata from a dictionary."""
        return cls(
            index=int(data.get("index", 0)),
            title=str(data.get("title", "")),
            url=str(data.get("url", "")),
            folder=data.get("folder") if isinstance(data.get("folder"), str) else None,
        )


@dataclass
class VolumeMeta:
    """Metadata for a manga volume."""

    name: str
    number: int
    cover_url: str | None = None
    cover_file: str | None = None
    chapters: list[ChapterMeta] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Serialize volume metadata to a dictionary."""
        return {
            "name": self.name,
            "number": self.number,
            "cover_url": self.cover_url,
            "cover_file": self.cover_file,
            "chapters": [ch.to_dict() for ch in self.chapters],
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> VolumeMeta:
        """Deserialize volume metadata from a dictionary."""
        chapters_raw = data.get("chapters", [])
        chapters = []
        if isinstance(chapters_raw, list):
            for item in chapters_raw:
                if isinstance(item, dict):
                    chapters.append(ChapterMeta.from_dict(item))

        cover_url = data.get("cover_url")
        cover_file = data.get("cover_file")

        return cls(
            name=str(data.get("name", "")),
            number=int(data.get("number", 0)),
            cover_url=cover_url if isinstance(cover_url, str) else None,
            cover_file=cover_file if isinstance(cover_file, str) else None,
            chapters=chapters,
        )


# pylint: disable=too-many-instance-attributes
@dataclass
class MangaMetadata:
    """Complete metadata for a manga series."""

    title: str
    slug: str
    url: str
    manga_type: str = "Manga"
    reading_direction: str = "rtl"
    author: str = ""
    artist: str = ""
    year: str = ""
    status: str = ""
    cover_url: str | None = None
    cover_file: str | None = None
    volumes: list[VolumeMeta] = field(default_factory=list)
    uncollected_chapters: list[ChapterMeta] = field(default_factory=list)
    schema_version: int = METADATA_SCHEMA_VERSION

    def to_dict(self) -> dict[str, object]:
        """Serialize manga metadata to a dictionary."""
        return {
            "title": self.title,
            "slug": self.slug,
            "url": self.url,
            "manga_type": self.manga_type,
            "reading_direction": self.reading_direction,
            "author": self.author,
            "artist": self.artist,
            "year": self.year,
            "status": self.status,
            "cover_url": self.cover_url,
            "cover_file": self.cover_file,
            "volumes": [vol.to_dict() for vol in self.volumes],
            "uncollected_chapters": [ch.to_dict() for ch in self.uncollected_chapters],
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> MangaMetadata:
        """Deserialize manga metadata from a dictionary."""
        volumes_raw = data.get("volumes", [])
        volumes = []
        if isinstance(volumes_raw, list):
            for item in volumes_raw:
                if isinstance(item, dict):
                    volumes.append(VolumeMeta.from_dict(item))

        uncollected_raw = data.get("uncollected_chapters", [])
        uncollected = []
        if isinstance(uncollected_raw, list):
            for item in uncollected_raw:
                if isinstance(item, dict):
                    uncollected.append(ChapterMeta.from_dict(item))

        cover_url = data.get("cover_url")
        cover_file = data.get("cover_file")

        return cls(
            title=str(data.get("title", "")),
            slug=str(data.get("slug", "")),
            url=str(data.get("url", "")),
            manga_type=str(data.get("manga_type", "Manga")),
            reading_direction=str(data.get("reading_direction", "rtl")),
            author=str(data.get("author", "")),
            artist=str(data.get("artist", "")),
            year=str(data.get("year", "")),
            status=str(data.get("status", "")),
            cover_url=cover_url if isinstance(cover_url, str) else None,
            cover_file=cover_file if isinstance(cover_file, str) else None,
            volumes=volumes,
            uncollected_chapters=uncollected,
            schema_version=int(data.get("schema_version", METADATA_SCHEMA_VERSION)),
        )


def slugify_title(name: str) -> str:
    """Convert a title to a URL-friendly slug."""
    s = name.lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write bytes to target atomically using a temporary part file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part_path = target.with_name(f"{target.name}.part")
    try:
        with part_path.open("wb") as f:
            f.write(data)
        part_path.replace(target)
    except Exception:
        if part_path.exists():
            part_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(target: Path, text: str) -> None:
    """Write text to target atomically using a temporary part file."""
    _atomic_write_bytes(target, text.encode("utf-8"))


def _clean_chapter_title(anchor: Tag) -> str:
    """Extract clean chapter title from an anchor tag."""
    span = anchor.select_one("span.d-inline-block")
    if span:
        raw_text = span.get_text(" ", strip=True)
    else:
        raw_text = anchor.get_text(" ", strip=True)

    raw_text = _DATE_SUFFIX_RE.sub("", raw_text)
    return re.sub(r"\s+", " ", raw_text).strip()


def _parse_dl_fields(soup: BeautifulSoup) -> dict[str, str]:
    """Parse metadata fields from <dl> blocks."""
    fields: dict[str, str] = {}

    for dl in soup.find_all("dl"):
        dts = dl.find_all("dt")
        dds = dl.find_all("dd")

        if dts and dds:
            for dt, dd in zip(dts, dds):
                label = dt.get_text(" ", strip=True).lower().rstrip(":").strip()
                value = dd.get_text(" ", strip=True)
                value = re.sub(r"\s*,\s*", ", ", value).strip()

                if label:
                    fields[label] = value

    return fields


def _extract_slug_from_url(url: str) -> str:
    """Extract slug from a MangaWorld URL."""
    match = _MANGA_URL_RE.search(url)
    if match:
        return match.group(2)
    return ""


def _resolve_cover_url(soup: BeautifulSoup) -> str | None:
    """Find the cover image URL in the page."""
    img = soup.select_one("img.rounded[src]")
    if img and img.get("src"):
        return img["src"]

    img = soup.select_one(".thumb img[src]")
    if img and img.get("src"):
        return img["src"]

    meta = soup.select_one('meta[property="og:image"][content]')
    if meta and meta.get("content"):
        return meta["content"]

    return None


def _extract_volumes(
    soup: BeautifulSoup,
) -> tuple[list[VolumeMeta], set[str], int]:
    """Extract volumes and chapters in ascending reading order."""
    volumes: list[VolumeMeta] = []
    seen_urls: set[str] = set()
    global_index = 1

    valid_vols = []
    for vol_tag in soup.find_all("div", class_="volume"):
        name_el = vol_tag.select_one(".volume-name")
        vol_name = name_el.get_text(" ", strip=True) if name_el else ""
        if vol_name and vol_tag.find_all("a", href=re.compile(r"/read/")):
            valid_vols.append((extract_volume_number(vol_name), vol_name, vol_tag))

    valid_vols.sort(key=lambda item: (item[0], item[1]))

    for vol_num, vol_name, vol_tag in valid_vols:
        ch_anchors = list(reversed(vol_tag.find_all("a", href=re.compile(r"/read/"))))
        vol_chapters: list[ChapterMeta] = []
        for anchor in ch_anchors:
            href = anchor.get("href", "")
            if not href or href in seen_urls:
                continue
            seen_urls.add(href)
            vol_chapters.append(
                ChapterMeta(
                    index=global_index,
                    title=_clean_chapter_title(anchor),
                    url=href,
                )
            )
            global_index += 1

        cover_img = vol_tag.select_one("img[data-cover]")
        vol_cover_url = cover_img.get("data-cover") if cover_img else None
        volumes.append(
            VolumeMeta(
                name=vol_name,
                number=vol_num,
                cover_url=vol_cover_url,
                chapters=vol_chapters,
            )
        )

    return volumes, seen_urls, global_index


def _extract_uncollected_chapters(
    soup: BeautifulSoup,
    seen_urls: set[str],
    start_index: int,
) -> list[ChapterMeta]:
    """Extract chapters not assigned to any volume in reading order."""
    chapters: list[ChapterMeta] = []
    global_index = start_index
    all_anchors = list(reversed(soup.find_all("a", href=re.compile(r"/read/"))))
    for anchor in all_anchors:
        href = anchor.get("href", "")
        if not href or href in seen_urls:
            continue
        seen_urls.add(href)
        chapters.append(
            ChapterMeta(
                index=global_index,
                title=_clean_chapter_title(anchor),
                url=href,
            )
        )
        global_index += 1
    return chapters


def extract_manga_metadata(soup: BeautifulSoup, url: str) -> MangaMetadata:
    """Extract full manga metadata from a parsed page."""
    slug = _extract_slug_from_url(url)
    title_el = soup.select_one("h1.name, h1")
    title = (
        title_el.get_text(" ", strip=True)
        if title_el
        else slug.replace("-", " ").title()
    )
    fields = _parse_dl_fields(soup)
    manga_type = fields.get("tipo", "Manga") or "Manga"
    reading_direction = (
        "ltr" if manga_type.strip().lower() in {"manhwa", "webtoon"} else "rtl"
    )
    volumes, seen_urls, next_index = _extract_volumes(soup)
    uncollected = _extract_uncollected_chapters(soup, seen_urls, next_index)

    return MangaMetadata(
        title=title,
        slug=slug,
        url=url,
        manga_type=manga_type,
        reading_direction=reading_direction,
        author=fields.get("autore", "") or fields.get("autori", ""),
        artist=fields.get("artista", "") or fields.get("artisti", ""),
        year=fields.get("anno di uscita", "") or fields.get("anno", ""),
        status=fields.get("stato", ""),
        cover_url=_resolve_cover_url(soup),
        volumes=volumes,
        uncollected_chapters=uncollected,
    )


def _fetch_soup_sync(
    session: requests.Session, url: str, timeout: int = 15
) -> BeautifulSoup:
    """Fetch a page and return parsed BeautifulSoup object."""
    resp = session.get(url, headers=FETCH_HEADERS, timeout=timeout)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")

    script = soup.find("script", string=re.compile(r"document\.cookie"))
    if script:
        cookie_match = re.search(COOKIE_REGEX, script.string or "")
        link_match = re.search(LINK_REGEX, script.string or "")

        if cookie_match and link_match:
            cookie_val = cookie_match.group(1)
            redirect_url = link_match.group(1)

            headers = {**FETCH_HEADERS, "Cookie": cookie_val}
            resp2 = session.get(redirect_url, headers=headers, timeout=timeout)
            resp2.raise_for_status()
            soup = BeautifulSoup(resp2.text, "html.parser")

    return soup


def search_manga_url(
    query: str,
    timeout: int = 15,
    base_url: str = MANGAWORLD_BASE_URL,
) -> list[tuple[str, str]]:
    """Search for manga URLs matching a query."""
    url = f"{base_url}/archive?keyword={quote_plus(query)}"

    with requests.Session() as session:
        soup = _fetch_soup_sync(session, url, timeout=timeout)

    candidates: dict[str, str] = {}
    for a in soup.find_all("a", href=re.compile(r"/manga/")):
        href = a.get("href", "")
        if not _MANGA_URL_RE.search(href):
            continue

        text = a.get_text(" ", strip=True)
        if href not in candidates or (not candidates[href] and text):
            candidates[href] = text

    target_slug = slugify_title(query)
    ranked: list[tuple[int, str, str]] = []

    for href, title in candidates.items():
        slug = _extract_slug_from_url(href)
        if slug == target_slug:
            rank = 0
        elif slug.startswith(target_slug):
            rank = 1
        elif target_slug in slug:
            rank = 2
        else:
            rank = 3

        ranked.append((rank, title, href))

    ranked.sort(key=lambda x: (x[0], x[1]))
    return [(title, url) for _, title, url in ranked]


def resolve_manga_url(
    manga_dir: Path,
    explicit_url: str | None = None,
    *,
    interactive: bool = True,
    timeout: int = 15,
) -> str | None:
    """Resolve the correct MangaWorld URL for a given directory."""
    if explicit_url:
        return explicit_url.strip()

    candidates = search_manga_url(manga_dir.name, timeout=timeout)
    if not candidates:
        return None

    target_slug = slugify_title(manga_dir.name)
    chosen: str | None = candidates[0][1]
    is_exact = _extract_slug_from_url(chosen) == target_slug

    if not is_exact and len(candidates) > 1 and interactive and sys.stdin.isatty():
        console = Console()
        console.print("\n[bold]Multiple manga found:[/bold]")
        for i, (title, url) in enumerate(candidates[:10], 1):
            console.print(f"  {i}. {title} ({url})")

        choice = Prompt.ask(
            "Select number (or 'skip' to use first)",
            default="1",
            console=console,
        )
        if choice.lower() in {"0", "skip"}:
            chosen = None
        else:
            try:
                idx = int(choice) - 1
                if 0 <= idx < len(candidates):
                    chosen = candidates[idx][1]
            except ValueError:
                pass

    return chosen


def _cover_extension(url: str) -> str:
    """Get file extension from a URL."""
    path = url.split("?", maxsplit=1)[0]
    ext = Path(path).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        return ".jpg"
    return ext


def _download_single_cover(
    url: str,
    target_path: Path,
    timeout: int = 15,
) -> bool:
    """Download a single cover image safely across worker threads."""
    if target_path.exists() and target_path.stat().st_size > 0:
        return True

    try:
        headers = {**HEADERS, "Referer": f"{MANGAWORLD_BASE_URL}/"}
        resp = requests.get(url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        _atomic_write_bytes(target_path, resp.content)
        return True
    except requests.RequestException as e:
        logger.warning("Failed to download cover %s: %s", url, e)
        return False


def _collect_cover_jobs(
    covers_dir: Path, metadata: MangaMetadata
) -> list[tuple[object, str, Path, str]]:
    """Build list of (owner, url, target_path, relative_path) cover tasks."""
    jobs: list[tuple[object, str, Path, str]] = []
    if metadata.cover_url:
        ext = _cover_extension(metadata.cover_url)
        filename = f"series{ext}"
        jobs.append(
            (
                metadata,
                metadata.cover_url,
                covers_dir / filename,
                f"{COVERS_DIRNAME}/{filename}",
            )
        )
    for idx, vol in enumerate(metadata.volumes):
        if not vol.cover_url:
            continue
        ext = _cover_extension(vol.cover_url)
        num = vol.number if vol.number > 0 else idx + 1
        filename = f"vol_{num:03d}{ext}"
        jobs.append(
            (vol, vol.cover_url, covers_dir / filename, f"{COVERS_DIRNAME}/{filename}")
        )
    return jobs


def download_metadata_covers(
    manga_dir: Path,
    metadata: MangaMetadata,
    timeout: int = 15,
) -> bool:
    """Download all missing covers for a manga concurrently."""
    covers_dir = manga_dir / COVERS_DIRNAME
    jobs = _collect_cover_jobs(covers_dir, metadata)
    missing = [
        job for job in jobs if not (job[2].exists() and job[2].stat().st_size > 0)
    ]
    succeeded: set[Path] = {job[2] for job in jobs} - {job[2] for job in missing}

    if missing:
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(_download_single_cover, url, target, timeout): target
                for _, url, target, _ in missing
            }
            for future, target in futures.items():
                if future.result():
                    succeeded.add(target)

    changed = False
    for owner, _, target, rel_path in jobs:
        if target in succeeded and owner.cover_file != rel_path:
            owner.cover_file = rel_path
            changed = True
    return changed


def save_metadata(manga_dir: Path, metadata: MangaMetadata) -> Path:
    """Save metadata to disk."""
    target = manga_dir / METADATA_FILENAME
    data = json.dumps(metadata.to_dict(), indent=2, ensure_ascii=False)
    _atomic_write_text(target, data)
    return target


def load_metadata(manga_dir: Path) -> MangaMetadata | None:
    """Load metadata from disk."""
    path = manga_dir / METADATA_FILENAME
    if not path.exists():
        return None

    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
        return MangaMetadata.from_dict(data)
    except (json.JSONDecodeError, OSError, ValueError) as e:
        logger.warning("Failed to load metadata from %s: %s", path, e)
        return None


def ensure_metadata(  # pylint: disable=too-many-arguments
    manga_dir: Path,
    *,
    url: str | None = None,
    refresh: bool = False,
    offline: bool = False,
    download_covers: bool = True,
    interactive: bool = True,
    timeout: int = TIMEOUT,
) -> MangaMetadata | None:
    """Ensure metadata exists and is up-to-date."""
    cached = load_metadata(manga_dir)

    if cached is not None and not refresh:
        if download_covers and not offline:
            changed = download_metadata_covers(manga_dir, cached, timeout=timeout)
            if changed:
                save_metadata(manga_dir, cached)
        return cached

    if offline:
        return cached

    try:
        resolved_url = resolve_manga_url(
            manga_dir, url, interactive=interactive, timeout=timeout
        )
        if not resolved_url:
            logger.warning("Could not resolve URL for %s", manga_dir.name)
            return cached

        with requests.Session() as session:
            soup = _fetch_soup_sync(session, resolved_url, timeout=timeout)

        metadata = extract_manga_metadata(soup, resolved_url)

        if download_covers:
            download_metadata_covers(manga_dir, metadata, timeout=timeout)

        save_metadata(manga_dir, metadata)

        return metadata

    except (requests.RequestException, OSError, ValueError) as e:
        logger.warning("Failed to fetch metadata for %s: %s", manga_dir.name, e)
        return cached
