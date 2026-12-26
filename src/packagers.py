"""Pure-Python O(1)-memory packagers for EPUB 3, Streaming PDF 1.4, and CBZ."""

from __future__ import annotations

import io
import logging
import uuid
import zipfile
import zlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from xml.sax.saxutils import escape, quoteattr

from PIL import Image

from .image_processor import ProcessedPage

logger = logging.getLogger(__name__)


@dataclass
class BundleMetadata:  # pylint: disable=too-many-instance-attributes
    """Metadata describing the bundle being created."""

    title: str
    series: str
    volume_number: int | None = None
    author: str = ""
    artist: str = ""
    language: str = "it"
    reading_direction: str = "rtl"
    is_webtoon: bool = False


class BasePackager(ABC):  # pylint: disable=too-many-instance-attributes
    """Abstract base class for all bundle packagers."""

    def __init__(self, output_path: Path, meta: BundleMetadata) -> None:
        self.output_path = Path(output_path)
        self.part_path = self.output_path.with_name(f"{self.output_path.name}.part")
        self.meta = meta
        self.page_count = 0
        self._has_cover = False
        self._closed = False
        self._pending_chapter: str | None = None
        self._estimated_bytes = 0

        self.output_path.parent.mkdir(parents=True, exist_ok=True)

    def __enter__(self) -> BasePackager:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if exc_type is not None and not self._closed:
            logger.debug("Exception in packager context, aborting")
            self.abort()

    def add_chapter(self, title: str) -> None:
        """Set the pending chapter title for the next page."""
        self._pending_chapter = title

    def estimate_size(self) -> int:
        """Return the running byte estimate including payload and overhead."""
        return self._estimated_bytes

    @abstractmethod
    def set_cover(self, page: ProcessedPage) -> None:
        """Set the cover image for the bundle."""

    @abstractmethod
    def add_page(self, page: ProcessedPage) -> None:
        """Add a single page to the bundle."""

    @abstractmethod
    def finalize(self) -> Path:
        """Finalize the bundle and return the output path."""

    @abstractmethod
    def abort(self) -> None:
        """Abort the bundle creation and clean up temporary files."""

    def _safe_unlink_part(self) -> None:
        """Unlink the part file if it exists."""
        self.part_path.unlink(missing_ok=True)


class EpubPackager(BasePackager):  # pylint: disable=too-many-instance-attributes
    """EPUB 3 Fixed-Layout packager optimized for e-readers."""

    def __init__(self, output_path: Path, meta: BundleMetadata) -> None:
        super().__init__(output_path, meta)
        self._zip = zipfile.ZipFile(self.part_path, "w")  # pylint: disable=consider-using-with

        # mimetype must be first and stored uncompressed
        self._zip.writestr(
            zipfile.ZipInfo("mimetype", date_time=(1980, 1, 1, 0, 0, 0)),
            b"application/epub+zip",
            compress_type=zipfile.ZIP_STORED,
        )

        container_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            "  <rootfiles>\n"
            '    <rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/>\n'
            "  </rootfiles>\n"
            "</container>"
        )
        self._zip.writestr(
            "META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED
        )

        css_content = (
            "@page { margin: 0; padding: 0; }\n"
            "html, body { margin: 0; padding: 0; width: 100%; height: 100%; "
            "overflow: hidden; background: #000; }\n"
            "svg { display: block; width: 100%; height: 100%; margin: 0; padding: 0; }"
        )
        self._zip.writestr(
            "OEBPS/styles/page.css", css_content, compress_type=zipfile.ZIP_DEFLATED
        )

        self._manifest_items: list[tuple[str, str, str, str | None]] = []
        self._spine_items: list[str] = []
        self._chapters: list[tuple[str, str]] = []
        self._estimated_bytes = 4096

    def _make_page_xhtml(
        self, title: str, width: int, height: int, img_href: str
    ) -> str:
        """Generate XHTML content for a single page."""
        esc_title = escape(title)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            f'xml:lang="{self.meta.language}">\n'
            f"<head><title>{esc_title}</title>\n"
            f'<meta name="viewport" content="width={width}, height={height}"/>\n'
            '<link rel="stylesheet" type="text/css" href="../styles/page.css"/>\n'
            "</head>\n"
            "<body>\n"
            '<svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink" version="1.1" '
            f'width="100%" height="100%" viewBox="0 0 {width} {height}">'
            f'<image width="{width}" height="{height}" '
            f'xlink:href="../{img_href}"/></svg>\n'
            "</body>\n"
            "</html>"
        )

    def set_cover(self, page: ProcessedPage) -> None:
        """Set the cover image."""
        if self._has_cover:
            return

        img_rel = f"images/cover{page.extension}"
        xhtml_rel = "xhtml/cover.xhtml"

        self._zip.writestr(
            f"OEBPS/{img_rel}", page.data, compress_type=zipfile.ZIP_STORED
        )

        # Add manifest item for image
        self._manifest_items.append(
            ("cover-image", img_rel, page.media_type, "cover-image")
        )

        xhtml_content = self._make_page_xhtml(
            "Copertina", page.width, page.height, img_rel
        )
        self._zip.writestr(
            f"OEBPS/{xhtml_rel}", xhtml_content, compress_type=zipfile.ZIP_DEFLATED
        )

        # Add manifest item for xhtml
        self._manifest_items.append(
            ("page-cover", xhtml_rel, "application/xhtml+xml", "svg")
        )

        # Insert at start of spine
        self._spine_items.insert(0, "page-cover")

        self._has_cover = True
        self._estimated_bytes += len(page.data) + 1024

    def add_page(self, page: ProcessedPage) -> None:
        """Add a page to the EPUB."""
        self.page_count += 1
        idx = self.page_count

        img_rel = f"images/page_{idx:05d}{page.extension}"
        xhtml_rel = f"xhtml/page_{idx:05d}.xhtml"

        self._zip.writestr(
            f"OEBPS/{img_rel}", page.data, compress_type=zipfile.ZIP_STORED
        )

        w = page.width if hasattr(page, "width") else 0
        h = page.height if hasattr(page, "height") else 0

        xhtml_content = self._make_page_xhtml(f"Page {idx}", w, h, img_rel)
        self._zip.writestr(
            f"OEBPS/{xhtml_rel}", xhtml_content, compress_type=zipfile.ZIP_DEFLATED
        )

        # Manifest items
        self._manifest_items.append((f"img_{idx:05d}", img_rel, page.media_type, None))
        self._manifest_items.append(
            (f"page_{idx:05d}", xhtml_rel, "application/xhtml+xml", "svg")
        )

        # Spine item
        self._spine_items.append(f"page_{idx:05d}")

        # Chapter tracking
        if self._pending_chapter is not None:
            self._chapters.append((self._pending_chapter, xhtml_rel))
            self._pending_chapter = None

        self._estimated_bytes += len(page.data) + 1024

    def _write_nav_files(self, nav_entries: list[tuple[str, str]]) -> None:
        """Write EPUB 3 toc.xhtml and EPUB 2 toc.ncx navigation files."""
        nav_items_xml = "".join(
            f'<li><a href="{href}">{escape(title)}</a></li>\n'
            for title, href in nav_entries
        )
        toc_xhtml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops">\n'
            "<head><title>Table of Contents</title></head>\n"
            "<body>\n"
            '<nav epub:type="toc" id="toc">\n'
            "<h1>Table of Contents</h1>\n"
            f"<ol>{nav_items_xml}</ol>\n"
            "</nav>\n"
            "</body>\n"
            "</html>"
        )
        self._zip.writestr(
            "OEBPS/toc.xhtml", toc_xhtml, compress_type=zipfile.ZIP_DEFLATED
        )

        ncx_items = "".join(
            f'<navPoint id="navpoint-{order}" playOrder="{order}">\n'
            f"  <navLabel><text>{escape(title)}</text></navLabel>\n"
            f'  <content src="{href}"/>\n'
            "</navPoint>\n"
            for order, (title, href) in enumerate(nav_entries, start=1)
        )
        ncx_content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            "  <head>\n"
            f'    <meta name="dtb:uid" content="{uuid.uuid4()}"/>\n'
            "  </head>\n"
            f"  <docTitle><text>{escape(self.meta.title)}</text></docTitle>\n"
            "  <navMap>\n"
            f"{ncx_items}"
            "  </navMap>\n"
            "</ncx>"
        )
        self._zip.writestr(
            "OEBPS/toc.ncx", ncx_content, compress_type=zipfile.ZIP_DEFLATED
        )

    def _build_opf_content(self) -> str:
        """Build the EPUB 3 package document (content.opf)."""
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        base_manifest = [
            '<item id="nav" href="toc.xhtml" '
            'media-type="application/xhtml+xml" properties="nav"/>\n',
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>\n',
            '<item id="css" href="styles/page.css" media-type="text/css"/>\n',
        ]
        item_lines = [
            f'<item id="{item_id}" href="{href}" media-type="{media_type}"'
            f"{f' properties={quoteattr(props)}' if props else ''}/>\n"
            for item_id, href, media_type, props in self._manifest_items
        ]
        manifest_xml = "".join(base_manifest + item_lines)
        spine_xml = "".join(
            f'<itemref idref="{item_id}"/>\n' for item_id in self._spine_items
        )
        creator = self.meta.author or self.meta.artist
        creator_tag = f"<dc:creator>{escape(creator)}</dc:creator>" if creator else ""
        series_meta = ""
        if self.meta.series:
            series_meta = (
                '<meta property="belongs-to-collection" id="series-col">'
                f"{escape(self.meta.series)}</meta>\n"
                '<meta refines="#series-col" property="collection-type">'
                "series</meta>\n"
            )
            if self.meta.volume_number is not None:
                series_meta += (
                    '<meta refines="#series-col" property="group-position">'
                    f"{self.meta.volume_number}</meta>\n"
                )
        cover_meta = (
            '<meta name="cover" content="cover-image"/>' if self._has_cover else ""
        )
        spread_val = "none" if self.meta.is_webtoon else "auto"
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
            'unique-identifier="bookid" '
            'prefix="rendition: http://www.idpf.org/vocab/rendition/#">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:dcterms="http://purl.org/dc/terms/">\n'
            f'    <dc:identifier id="bookid">{uuid.uuid4()}</dc:identifier>\n'
            f"    <dc:title>{escape(self.meta.title)}</dc:title>\n"
            f"    <dc:language>{self.meta.language}</dc:language>\n"
            f"{creator_tag}\n"
            f'    <meta property="dcterms:modified">{now}</meta>\n'
            '    <meta property="rendition:layout">pre-paginated</meta>\n'
            '    <meta property="rendition:orientation">auto</meta>\n'
            f'    <meta property="rendition:spread">{spread_val}</meta>\n'
            f"{series_meta}"
            f"{cover_meta}\n"
            "  </metadata>\n"
            "  <manifest>\n"
            f"{manifest_xml}"
            "  </manifest>\n"
            '  <spine toc="ncx" '
            f'page-progression-direction="{self.meta.reading_direction}">\n'
            f"{spine_xml}"
            "  </spine>\n"
            "</package>"
        )

    def finalize(self) -> Path:
        """Finalize the EPUB package."""
        if self._closed:
            return self.output_path

        nav_entries: list[tuple[str, str]] = []
        if self._has_cover:
            nav_entries.append(("Copertina", "xhtml/cover.xhtml"))
        nav_entries.extend(self._chapters)
        if not nav_entries and self._spine_items:
            nav_entries.append((self.meta.title, "xhtml/page_00001.xhtml"))

        self._write_nav_files(nav_entries)
        self._zip.writestr(
            "OEBPS/content.opf",
            self._build_opf_content(),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        self._zip.close()
        self.part_path.replace(self.output_path)
        self._closed = True
        return self.output_path

    def abort(self) -> None:
        """Abort EPUB creation."""
        try:
            if self._zip.fp is not None:
                self._zip.close()
        except (OSError, zipfile.BadZipFile):
            pass
        self._safe_unlink_part()
        self._closed = True


class StreamingPdfPackager(BasePackager):  # pylint: disable=too-many-instance-attributes
    """Streaming PDF 1.4 packager with O(1) memory usage."""

    def __init__(self, output_path: Path, meta: BundleMetadata) -> None:
        super().__init__(output_path, meta)
        self._fh = self.part_path.open("wb")  # pylint: disable=consider-using-with
        self._fh.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")

        self._next_obj_id = 3
        self._page_ids: list[int] = []
        self._offsets: dict[int, int] = {}
        self._chapters: list[tuple[str, int]] = []
        self._estimated_bytes = 2048

    def _alloc_id(self) -> int:
        """Allocate the next object ID."""
        obj_id = self._next_obj_id
        self._next_obj_id += 1
        return obj_id

    def _write_obj(self, obj_id: int, body: bytes) -> None:
        """Write a PDF object to the file."""
        self._offsets[obj_id] = self._fh.tell()
        header = f"{obj_id} 0 obj\n".encode("ascii")
        footer = b"\nendobj\n"
        self._fh.write(header)
        self._fh.write(body)
        self._fh.write(footer)

    def _encode_pdf_utf16(self, text: str) -> str:
        """Encode text as UTF-16BE hex string for PDF."""
        return f"<FEFF{text.encode('utf-16-be').hex().upper()}>"

    def _embed_image(self, page: ProcessedPage) -> tuple[int, int, int]:
        """Embed an image as a PDF XObject. Returns (obj_id, width, height)."""
        w = page.width if hasattr(page, "width") else 0
        h = page.height if hasattr(page, "height") else 0

        # Fallback dimensions if not present in ProcessedPage
        if w == 0 or h == 0:
            with Image.open(io.BytesIO(page.data)) as im:
                w, h = im.size

        if page.media_type == "image/jpeg":
            cs = "/DeviceGray" if page.color_space == "L" else "/DeviceRGB"
            img_bytes = page.data
            filter_name = "/DCTDecode"
        else:
            with Image.open(io.BytesIO(page.data)) as im:
                mode = "L" if page.color_space == "L" else "RGB"
                if im.mode != mode:
                    im = im.convert(mode)
                img_bytes = zlib.compress(im.tobytes(), level=6)
            cs = "/DeviceGray" if page.color_space == "L" else "/DeviceRGB"
            filter_name = "/FlateDecode"

        img_obj_id = self._alloc_id()

        dict_str = (
            f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} "
            f"/ColorSpace {cs} /BitsPerComponent 8 /Filter {filter_name} "
            f"/Length {len(img_bytes)} >>\nstream\n"
        ).encode("ascii")

        body = dict_str + img_bytes + b"\nendstream\n"
        self._write_obj(img_obj_id, body)

        return img_obj_id, w, h

    def _append_page_object(self, page: ProcessedPage) -> int:
        """Append a page object to the PDF. Returns the page object ID."""
        img_id, w, h = self._embed_image(page)

        scale = 72.0 / 96.0
        w_pt = w * scale
        h_pt = h * scale

        if max(w_pt, h_pt) > 14000:
            factor = 14000.0 / max(w_pt, h_pt)
            w_pt *= factor
            h_pt *= factor

        content = f"q {w_pt:.2f} 0 0 {h_pt:.2f} 0 0 cm /Im0 Do Q\n".encode("ascii")

        content_id = self._alloc_id()
        content_body = (
            (f"<< /Length {len(content)} >>\nstream\n").encode("ascii")
            + content
            + b"endstream"
        )
        self._write_obj(content_id, content_body)

        page_id = self._alloc_id()
        page_dict = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/Resources << /XObject << /Im0 {img_id} 0 R >> >> "
            f"/MediaBox [0 0 {w_pt:.2f} {h_pt:.2f}] "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        self._write_obj(page_id, page_dict)

        return page_id

    def set_cover(self, page: ProcessedPage) -> None:
        """Set the cover image for the PDF."""
        if self._has_cover:
            return

        page_id = self._append_page_object(page)
        self._page_ids.insert(0, page_id)
        self._has_cover = True
        self._estimated_bytes = self._fh.tell()

    def add_page(self, page: ProcessedPage) -> None:
        """Add a page to the PDF."""
        self.page_count += 1
        page_id = self._append_page_object(page)
        self._page_ids.append(page_id)

        if self._pending_chapter is not None:
            self._chapters.append((self._pending_chapter, page_id))
            self._pending_chapter = None

        self._estimated_bytes = self._fh.tell()

    def _write_outlines(self) -> int:
        """Write PDF outline bookmarks and return root object ID (0 if empty)."""
        if not self._chapters:
            return 0
        outlines_root_id = self._alloc_id()
        item_ids = [self._alloc_id() for _ in self._chapters]
        for idx, (title, page_id) in enumerate(self._chapters):
            prev_ref = f"/Prev {item_ids[idx - 1]} 0 R " if idx > 0 else ""
            next_ref = (
                f"/Next {item_ids[idx + 1]} 0 R " if idx < len(item_ids) - 1 else ""
            )
            body = (
                f"<< /Title {self._encode_pdf_utf16(title)} "
                f"/Parent {outlines_root_id} 0 R {prev_ref}{next_ref}"
                f"/Dest [{page_id} 0 R /Fit] >>"
            ).encode("ascii")
            self._write_obj(item_ids[idx], body)
        root_body = (
            f"<< /Type /Outlines /First {item_ids[0]} 0 R "
            f"/Last {item_ids[-1]} 0 R /Count {len(item_ids)} >>"
        ).encode("ascii")
        self._write_obj(outlines_root_id, root_body)
        return outlines_root_id

    def _write_xref_and_trailer(self, info_id: int) -> None:
        """Write PDF xref table and trailer."""
        max_id = self._next_obj_id - 1
        xref_offset = self._fh.tell()
        self._fh.write(f"xref\n0 {max_id + 1}\n".encode("ascii"))
        self._fh.write(b"0000000000 65535 f \n")
        for obj_id in range(1, max_id + 1):
            offset = self._offsets.get(obj_id, 0)
            self._fh.write(f"{offset:010d} 00000 n \n".encode("ascii"))
        trailer = (
            f"trailer\n<< /Size {max_id + 1} /Root 1 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
        self._fh.write(trailer)

    def finalize(self) -> Path:
        """Finalize the PDF."""
        if self._closed:
            return self.output_path

        outlines_root_id = self._write_outlines()
        info_id = self._alloc_id()
        title_hex = self._encode_pdf_utf16(self.meta.title)
        author_part = (
            f"/Author {self._encode_pdf_utf16(self.meta.author)} "
            if self.meta.author
            else ""
        )
        info_body = (
            f"<< /Title {title_hex} {author_part}/Creator (MangaWorldDownloader) >>"
        ).encode("ascii")
        self._write_obj(info_id, info_body)

        kids_str = " ".join(f"{pid} 0 R" for pid in self._page_ids)
        pages_body = (
            f"<< /Type /Pages /Kids [{kids_str}] /Count {len(self._page_ids)} >>"
        ).encode("ascii")
        self._write_obj(2, pages_body)

        direction_pdf = "/R2L" if self.meta.reading_direction == "rtl" else "/L2R"
        outlines_part = (
            f"/Outlines {outlines_root_id} 0 R /PageMode /UseOutlines "
            if outlines_root_id
            else ""
        )
        catalog_body = (
            f"<< /Type /Catalog /Pages 2 0 R "
            f"/ViewerPreferences << /Direction {direction_pdf} >> "
            f"{outlines_part}>>"
        ).encode("ascii")
        self._write_obj(1, catalog_body)

        self._write_xref_and_trailer(info_id)
        self._fh.close()
        self.part_path.replace(self.output_path)
        self._closed = True
        return self.output_path

    def abort(self) -> None:
        """Abort PDF creation."""
        try:
            if not self._fh.closed:
                self._fh.close()
        except OSError:
            pass
        self._safe_unlink_part()
        self._closed = True


class CbzPackager(BasePackager):
    """CBZ (ZIP) packager with ComicInfo.xml."""

    def __init__(self, output_path: Path, meta: BundleMetadata) -> None:
        super().__init__(output_path, meta)
        self._zip = zipfile.ZipFile(  # pylint: disable=consider-using-with
            self.part_path, "w", compression=zipfile.ZIP_STORED
        )
        self._bookmarks: list[tuple[int, str]] = []

    def set_cover(self, page: ProcessedPage) -> None:
        """Set the cover image."""
        if self._has_cover:
            return

        self._zip.writestr(f"0000_cover{page.extension}", page.data)
        self._has_cover = True
        self._estimated_bytes += len(page.data)

    def add_page(self, page: ProcessedPage) -> None:
        """Add a page to the CBZ."""
        self.page_count += 1
        self._zip.writestr(f"{self.page_count:05d}{page.extension}", page.data)

        if self._pending_chapter is not None:
            archive_image_index = (1 if self._has_cover else 0) + self.page_count - 1
            self._bookmarks.append((archive_image_index, self._pending_chapter))
            self._pending_chapter = None

        self._estimated_bytes += len(page.data)

    def finalize(self) -> Path:
        """Finalize the CBZ."""
        if self._closed:
            return self.output_path

        # Build ComicInfo.xml
        esc_title = escape(self.meta.title)
        esc_series = escape(self.meta.series)

        number_tag = (
            f"<Number>{self.meta.volume_number}</Number>"
            if self.meta.volume_number is not None
            else ""
        )
        writer_tag = (
            f"<Writer>{escape(self.meta.author)}</Writer>" if self.meta.author else ""
        )
        penciller_tag = (
            f"<Penciller>{escape(self.meta.artist)}</Penciller>"
            if self.meta.artist
            else ""
        )

        manga_val = (
            "YesAndRightToLeft" if self.meta.reading_direction == "rtl" else "No"
        )

        pages_xml = ""
        if self._has_cover:
            pages_xml += '<Page Image="0" Type="FrontCover"/>\n'

        for img_idx, title in self._bookmarks:
            bm_attr = quoteattr(title)
            pages_xml += f'<Page Image="{img_idx}" Bookmark={bm_attr}/>\n'

        comic_info = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ComicInfo xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            'xmlns:xsd="http://www.w3.org/2001/XMLSchema">\n'
            f"  <Title>{esc_title}</Title>\n"
            f"  <Series>{esc_series}</Series>\n"
            f"  {number_tag}\n"
            f"  {writer_tag}\n"
            f"  {penciller_tag}\n"
            f"  <PageCount>{self.page_count + int(self._has_cover)}</PageCount>\n"
            f"  <Manga>{manga_val}</Manga>\n"
            "  <Pages>\n"
            f"    {pages_xml}"
            "  </Pages>\n"
            "</ComicInfo>"
        )

        self._zip.writestr(
            "ComicInfo.xml", comic_info, compress_type=zipfile.ZIP_DEFLATED
        )

        self._zip.close()
        self.part_path.replace(self.output_path)
        self._closed = True
        return self.output_path

    def abort(self) -> None:
        """Abort CBZ creation."""
        try:
            if self._zip.fp is not None:
                self._zip.close()
        except (OSError, zipfile.BadZipFile):
            pass
        self._safe_unlink_part()
        self._closed = True


def create_packager(
    output_format: str, output_path: Path, meta: BundleMetadata
) -> BasePackager:
    """Factory function to create the appropriate packager."""
    fmt = output_format.lower().strip()
    if fmt == "epub":
        return EpubPackager(output_path, meta)
    if fmt == "pdf":
        return StreamingPdfPackager(output_path, meta)
    if fmt == "cbz":
        return CbzPackager(output_path, meta)
    raise ValueError(f"Unsupported output format: {output_format}")
