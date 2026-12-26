"""Unit tests for the smart manga/webtoon bundler pipeline."""

import io
import random
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from bs4 import BeautifulSoup
from PIL import Image

from src.bundler import (
    BundlerConfig,
    bundle_manga,
    discover_chapters,
    organize_chapters_into_volumes,
)
from src.image_processor import (
    EREADER_PROFILES,
    ProcessedPage,
    ProcessingOptions,
    apply_ereader_filter,
    detect_layout_and_direction,
    iter_manga_pages,
    iter_webtoon_pages,
)
from src.metadata_utils import (
    ChapterMeta,
    MangaMetadata,
    VolumeMeta,
    extract_manga_metadata,
    load_metadata,
    save_metadata,
)
from src.packagers import BundleMetadata, create_packager


def _save_img(path: Path, size, color, mode="RGB", fmt=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new(mode, size, color)
    if fmt is None:
        fmt = "PNG" if mode in ("RGBA", "P") else "JPEG"
    img.save(path, format=fmt)


def _make_chapter(dir_path: Path, name: str, n_pages=2):
    ch_dir = dir_path / name
    ch_dir.mkdir(parents=True, exist_ok=True)
    for i in range(n_pages):
        _save_img(ch_dir / f"page_{i + 1}.jpg", (800, 1200), (30 * i, 60, 90))


class TestMetadataUtils(unittest.TestCase):
    """Tests for MangaWorld metadata extraction and caching."""

    def test_extract_metadata_volume_and_chapter_ordering(self):
        """Verify reversed HTML volumes and chapters sort ascending."""
        html = """
        <h1 class="name">Test Manga</h1>
        <dl><dt>Autore</dt><dd>Author X</dd></dl>
        <dl><dt>Tipo</dt><dd>Manga</dd></dl>
        <dl><dt>Anno di uscita</dt><dd>2020</dd></dl>
        <div class="volume">
            <span class="volume-name">Volume 02</span>
            <a class="ch" href="/read/test/4">Cap 4 03 Novembre 2020</a>
            <a class="ch" href="/read/test/3">Cap 3 03 Novembre 2020</a>
        </div>
        <div class="volume">
            <span class="volume-name">Volume 01</span>
            <a class="ch" href="/read/test/2">Cap 2 03 Novembre 2020</a>
            <a class="ch" href="/read/test/1">Cap 1 03 Novembre 2020</a>
        </div>
        <a class="ch" href="/read/test/5">Extra 03 Novembre 2020</a>
        """
        soup = BeautifulSoup(html, "html.parser")
        meta = extract_manga_metadata(soup, "https://mangaworld.example/manga/test")

        vol_names = [v.name for v in meta.volumes]
        self.assertEqual(vol_names, ["Volume 01", "Volume 02"])
        self.assertEqual([c.index for c in meta.volumes[0].chapters], [1, 2])
        self.assertEqual([c.index for c in meta.volumes[1].chapters], [3, 4])
        self.assertEqual(meta.uncollected_chapters[0].index, 5)
        self.assertNotIn("Novembre", meta.volumes[0].chapters[0].title)
        self.assertEqual(meta.reading_direction, "rtl")

    def test_extract_manhwa_ltr_and_roundtrip(self):
        """Verify Manhwa defaults to LTR and metadata JSON round-trips cleanly."""
        html = """
        <h1 class="name">Test Manhwa</h1>
        <dl><dt>Tipo</dt><dd>Manhwa</dd></dl>
        """
        soup = BeautifulSoup(html, "html.parser")
        meta = extract_manga_metadata(soup, "https://mangaworld.example/manga/test-mh")
        self.assertEqual(meta.reading_direction, "ltr")

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            save_metadata(d, meta)
            loaded = load_metadata(d)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.title, "Test Manhwa")
            self.assertFalse(list(d.glob("*.part")))


class TestImageProcessor(unittest.TestCase):
    """Tests for layout detection, spread handling, and webtoon slicing."""

    def test_detect_layout(self):
        """Verify aspect-ratio heuristic detects manga vs webtoon."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            p1 = d / "a.jpg"
            _save_img(p1, (800, 1200), (0, 0, 0))
            layout, direction = detect_layout_and_direction(
                [[p1]], None, ProcessingOptions()
            )
            self.assertEqual((layout, direction), ("manga", "rtl"))

            p2 = d / "b.jpg"
            _save_img(p2, (400, 1800), (0, 0, 0))
            layout, direction = detect_layout_and_direction(
                [[p2]], None, ProcessingOptions()
            )
            self.assertEqual((layout, direction), ("webtoon", "ltr"))

    def test_spread_modes_and_square(self):
        """Verify split RTL/LTR, rotate, both, keep, and square protection."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spread.jpg"
            img = Image.new("RGB", (200, 100), (255, 0, 0))
            for x in range(100, 200):
                for y in range(100):
                    img.putpixel((x, y), (0, 0, 255))
            img.save(p, "JPEG")

            def run(spread_mode: str, direction: str = "rtl") -> list[ProcessedPage]:
                opts = ProcessingOptions(spread_mode=spread_mode)
                return list(iter_manga_pages([p], opts, direction))

            rtl_pages = run("split", "rtl")
            self.assertEqual(len(rtl_pages), 2)
            self.assertGreater(
                Image.open(io.BytesIO(rtl_pages[0].data)).getpixel((5, 5))[2],
                Image.open(io.BytesIO(rtl_pages[0].data)).getpixel((5, 5))[0],
            )
            self.assertGreater(
                Image.open(io.BytesIO(rtl_pages[1].data)).getpixel((5, 5))[0],
                Image.open(io.BytesIO(rtl_pages[1].data)).getpixel((5, 5))[2],
            )

            ltr_pages = run("split", "ltr")
            self.assertEqual(len(ltr_pages), 2)
            self.assertGreater(
                Image.open(io.BytesIO(ltr_pages[0].data)).getpixel((5, 5))[0],
                Image.open(io.BytesIO(ltr_pages[0].data)).getpixel((5, 5))[2],
            )
            self.assertGreater(
                Image.open(io.BytesIO(ltr_pages[1].data)).getpixel((5, 5))[2],
                Image.open(io.BytesIO(ltr_pages[1].data)).getpixel((5, 5))[0],
            )

            rot_img = Image.open(io.BytesIO(run("rotate")[0].data))
            self.assertLess(rot_img.width, rot_img.height)
            self.assertEqual(len(run("both")), 3)
            self.assertEqual(
                Image.open(io.BytesIO(run("keep")[0].data)).size, (200, 100)
            )

            sq = Path(tmp) / "square.jpg"
            _save_img(sq, (200, 200), (100, 100, 100))
            sq_pages = list(
                iter_manga_pages([sq], ProcessingOptions(spread_mode="split"), "rtl")
            )
            self.assertEqual(len(sq_pages), 1)
            sq_img = Image.open(io.BytesIO(sq_pages[0].data))
            self.assertEqual((sq_img.width, sq_img.height), (200, 200))

    def test_palette_rgba_and_jpeg_passthrough(self):
        """Verify palette/RGBA normalization and lossless JPEG passthrough."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            opts = ProcessingOptions()

            # grayscale P -> L
            gp = d / "gray_p.png"
            gimg = Image.new("P", (50, 50), 10)
            gimg.putpalette([i for i in range(256) for _ in range(3)])
            gimg.save(gp, "PNG")
            pages = list(iter_manga_pages([gp], opts, "rtl"))
            self.assertEqual(pages[0].color_space, "L")

            # color P -> RGB
            cp = d / "color_p.png"
            cimg = Image.new("P", (50, 50), 0)
            cimg.putpalette([255, 0, 0] + [0, 0, 0] * 255)
            cimg.save(cp, "PNG")
            pages = list(iter_manga_pages([cp], opts, "rtl"))
            self.assertEqual(pages[0].color_space, "RGB")

            # RGBA -> RGB
            rp = d / "rgba.png"
            Image.new("RGBA", (50, 50), (255, 0, 0, 255)).save(rp, "PNG")
            pages = list(iter_manga_pages([rp], opts, "rtl"))
            self.assertEqual(pages[0].color_space, "RGB")

            # default RGB JPEG passthrough: byte-identical
            jp = d / "pass.jpg"
            _save_img(jp, (100, 100), (200, 100, 50))
            pages = list(iter_manga_pages([jp], opts, "rtl"))
            self.assertEqual(pages[0].data, jp.read_bytes())

    def test_webtoon_stitches_seam_and_cuts_gutter(self):
        """Verify mid-artwork seams are stitched and cut on the white gutter."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # strip1: 200x220, top white (0..120), bottom stripes (120..220)
            s1 = Image.new("RGB", (200, 220), (255, 255, 255))
            for y in range(120, 220):
                for x in range(200):
                    s1.putpixel(
                        (x, y), (0, 0, 0) if (x // 10) % 2 == 0 else (255, 255, 255)
                    )
            p1 = d / "strip1.jpg"
            s1.save(p1, "JPEG")

            # strip2: 200x380, top stripes (0..60), white gutter (60..140), stripes
            s2 = Image.new("RGB", (200, 380), (255, 255, 255))
            for y in range(60):
                for x in range(200):
                    s2.putpixel(
                        (x, y), (0, 0, 0) if (x // 10) % 2 == 0 else (255, 255, 255)
                    )
            for y in range(140, 380):
                for x in range(200):
                    s2.putpixel(
                        (x, y), (0, 0, 0) if (x // 10) % 2 == 0 else (255, 255, 255)
                    )
            p2 = d / "strip2.jpg"
            s2.save(p2, "JPEG")

            opts = ProcessingOptions(
                webtoon_ratio=1.5, webtoon_min_ratio=0.7, webtoon_max_ratio=2.8
            )
            pages = list(iter_webtoon_pages([p1, p2], opts))
            self.assertGreaterEqual(len(pages), 1)
            first_img = Image.open(io.BytesIO(pages[0].data))
            self.assertGreaterEqual(first_img.height, 280)
            self.assertLessEqual(first_img.height, 360)

    def _save_textured(self, path: Path, width: int, height: int) -> Path:
        """Create a textured JPEG image to defeat blank-slice filtering."""
        img = Image.new("RGB", (width, height), (255, 255, 255))
        for y in range(height):
            for x in range(width):
                img.putpixel((x, y), (0, 0, 0) if (x + y) % 7 == 0 else (255, 255, 255))
        img.save(path, "JPEG")
        return path

    def test_webtoon_mixed_width_blank_and_nogutter(self):
        """Verify width normalization, blank removal, and no-gutter fallback."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            p1 = self._save_textured(d / "t1.jpg", 200, 500)
            p2 = self._save_textured(d / "t2.jpg", 190, 500)
            p3 = d / "spacer.jpg"
            _save_img(p3, (200, 400), (255, 255, 255))
            opts = ProcessingOptions(
                webtoon_ratio=1.5, webtoon_min_ratio=0.7, webtoon_max_ratio=2.8
            )
            for pg in iter_webtoon_pages([p1, p2, p3], opts):
                self.assertEqual(Image.open(io.BytesIO(pg.data)).width, 200)

            p4 = self._save_textured(d / "t3.jpg", 200, 900)
            pages2 = list(iter_webtoon_pages([p4], opts))
            self.assertGreater(len(pages2), 1)
            for pg in pages2:
                self.assertLessEqual(Image.open(io.BytesIO(pg.data)).height, 560)

    def test_ereader_kindle_profile(self):
        """Verify Kindle profile converts to grayscale and caps dimensions."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            p = d / "big.jpg"
            _save_img(p, (1800, 2600), (128, 64, 32))
            img = Image.open(p)
            profile = EREADER_PROFILES["kindle"]
            result = apply_ereader_filter(img, profile)
            self.assertEqual(result.mode, "L")
            self.assertLessEqual(result.width, 1236)
            self.assertLessEqual(result.height, 1648)


class TestPackagers(unittest.TestCase):
    """Tests for EPUB 3, Streaming PDF, and CBZ packagers."""

    def _make_page(self, size=(800, 1200), color=(100, 50, 200), fmt="JPEG"):
        buf = io.BytesIO()
        Image.new("RGB", size, color).save(buf, format=fmt)
        data = buf.getvalue()
        media_type = "image/jpeg" if fmt == "JPEG" else "image/png"
        extension = ".jpg" if fmt == "JPEG" else ".png"
        return ProcessedPage(
            data=data,
            width=size[0],
            height=size[1],
            color_space="RGB",
            media_type=media_type,
            extension=extension,
        )

    def test_epub_valid_structure(self):
        """Verify EPUB 3 mimetype, XML validity, RTL spine, and TOC entries."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "test.epub"
            meta = BundleMetadata(
                series="TestSeries", title="Test Title", reading_direction="rtl"
            )
            with create_packager("epub", out, meta) as pkg:
                pkg.set_cover(self._make_page())
                pkg.add_chapter("Capitolo 1")
                pkg.add_page(self._make_page(color=(200, 100, 50)))
                pkg.add_chapter("Capitolo 2")
                pkg.add_page(self._make_page(color=(50, 200, 100)))
                pkg.finalize()

            self.assertTrue(out.exists())
            with zipfile.ZipFile(out) as zf:
                entries = zf.namelist()
                self.assertEqual(entries[0], "mimetype")
                info = zf.getinfo("mimetype")
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                self.assertEqual(zf.read("mimetype"), b"application/epub+zip")

                for xml_name in (
                    "META-INF/container.xml",
                    "OEBPS/content.opf",
                    "OEBPS/toc.xhtml",
                    "OEBPS/toc.ncx",
                ):
                    ET.fromstring(zf.read(xml_name))

                opf = zf.read("OEBPS/content.opf").decode()
                self.assertIn("pre-paginated", opf)
                self.assertIn('page-progression-direction="rtl"', opf)

                toc_xhtml = zf.read("OEBPS/toc.xhtml").decode()
                toc_ncx = zf.read("OEBPS/toc.ncx").decode()
                self.assertIn("Capitolo 1", toc_xhtml)
                self.assertIn("Capitolo 2", toc_xhtml)
                self.assertIn("Capitolo 1", toc_ncx)
                self.assertIn("Capitolo 2", toc_ncx)

            self.assertFalse(list(Path(tmp).glob("*.part")))

    def test_streaming_pdf_xref_and_outlines(self):
        """Verify PDF 1.4 header, xref offsets, filters, and UTF-16BE outlines."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "test.pdf"
            meta = BundleMetadata(
                series="TestSeries", title="Test PDF", reading_direction="rtl"
            )
            with create_packager("pdf", out, meta) as pkg:
                pkg.set_cover(self._make_page())
                pkg.add_chapter("Capitolo 1")
                pkg.add_page(self._make_page(fmt="JPEG"))
                pkg.add_chapter("Capitolo 2: L'avventura è")
                pkg.add_page(self._make_page(fmt="PNG"))
                pkg.finalize()

            data = out.read_bytes()
            self.assertTrue(data.startswith(b"%PDF-1.4"))
            self.assertTrue(data.rstrip().endswith(b"%%EOF"))
            self.assertIn(b"/DCTDecode", data)
            self.assertIn(b"/FlateDecode", data)
            self.assertIn(b"/Outlines", data)
            self.assertIn(b"/Direction /R2L", data)
            self.assertIn(b"<FEFF", data)

            # Verify xref offsets point to valid objects
            idx = data.rfind(b"startxref")
            xref_offset = int(data[idx + 9 : data.find(b"%%EOF", idx)].strip())
            self.assertEqual(data[xref_offset : xref_offset + 4], b"xref")
            # Parse xref entries and verify offsets
            lines = data[xref_offset:].split(b"\n")
            i = 2  # skip 'xref' and '0 N' header lines
            obj_id = 0
            while i < len(lines):
                line = lines[i].strip()
                if not line or line.startswith(b"trailer"):
                    break
                parts = line.split()
                if len(parts) == 3 and parts[2] == b"n":
                    offset = int(parts[0])
                    expected = f"{obj_id} 0 obj\n".encode()
                    self.assertEqual(
                        data[offset : offset + len(expected)],
                        expected,
                        f"xref offset {offset} for obj {obj_id} mismatch",
                    )
                obj_id += 1
                i += 1

    def test_cbz_stored_and_comicinfo(self):
        """Verify CBZ uses ZIP_STORED and escapes ComicInfo.xml safely."""
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "test.cbz"
            meta = BundleMetadata(
                series="TestSeries", title='Cap "1"', reading_direction="rtl"
            )
            with create_packager("cbz", out, meta) as pkg:
                pkg.set_cover(self._make_page())
                pkg.add_chapter('Cap "1"')
                pkg.add_page(self._make_page(color=(200, 50, 50)))
                pkg.finalize()

            self.assertTrue(out.exists())
            with zipfile.ZipFile(out) as zf:
                for info in zf.infolist():
                    if info.filename.lower().endswith((".jpg", ".jpeg", ".png")):
                        self.assertEqual(info.compress_type, zipfile.ZIP_STORED)

                root = ET.fromstring(zf.read("ComicInfo.xml"))
                ns = {"ci": "https://metadata.openmanga.org/2014/comicinfo"}
                manga_el = root.find(".//ci:Manga", ns)
                if manga_el is None:
                    manga_el = root.find(".//Manga")
                self.assertIsNotNone(manga_el)
                self.assertIn("YesAndRightToLeft", manga_el.text or "")

                title_el = root.find(".//Title")
                if title_el is None:
                    title_el = root.find(".//ci:Title", ns)
                self.assertIsNotNone(title_el)
                self.assertEqual(title_el.text, 'Cap "1"')

                series_el = root.find(".//Series")
                if series_el is None:
                    series_el = root.find(".//ci:Series", ns)
                self.assertIsNotNone(series_el)
                self.assertEqual(series_el.text, "TestSeries")


class TestBundler(unittest.TestCase):
    """Tests for chapter ordering, chunking, and skip-existing behavior."""

    def test_natural_order_chunking_and_skip(self):
        """Verify natural sort order, max-size chunking, and skip-existing."""
        with tempfile.TemporaryDirectory() as tmp:
            manga_dir = Path(tmp) / "MyManga"
            manga_dir.mkdir()

            # Create 4 chapters with noisy ~120KB JPEGs
            for name in ("Chapter 1", "Chapter 2", "Chapter 3", "Chapter 10"):
                ch_dir = manga_dir / name
                ch_dir.mkdir()
                random.seed(42)
                img = Image.new("RGB", (800, 1200))
                pixels = [
                    tuple(random.randint(0, 255) for _ in range(3))
                    for _ in range(800 * 1200)
                ]
                img.putdata(pixels)
                img.save(ch_dir / "page_1.jpg", "JPEG", quality=95)

            # Verify natural sort order
            chapters, _ = discover_chapters(manga_dir)
            indices = [c.index for c in chapters]
            self.assertEqual(indices, [1, 2, 3, 10])

            config = BundlerConfig(
                output_format="cbz",
                max_size_mb=0.30,
                group_by="single",
                offline=True,
            )
            result = bundle_manga(manga_dir, config)

            # Assert >=2 parts with naming
            created = [str(f) for f in result.created_files]
            self.assertGreaterEqual(len(created), 2)
            self.assertTrue(any("Parte 1" in c for c in created))

            # No .part or __tmp_ files left
            leftovers = list(manga_dir.parent.glob("*.part")) + list(
                manga_dir.parent.glob("*.__tmp_*")
            )
            self.assertEqual(leftovers, [])

            # Re-run skips existing
            result2 = bundle_manga(manga_dir, config)
            self.assertEqual(result2.created_files, [])
            self.assertGreaterEqual(len(result2.skipped_files), 1)

    def test_organize_chapters_into_volumes(self):
        """Verify --organize-volumes groups flat chapters and is idempotent."""
        with tempfile.TemporaryDirectory() as tmp:
            manga_dir = Path(tmp) / "OrgManga"
            for idx in range(1, 6):
                _make_chapter(manga_dir, f"Chapter {idx}", n_pages=1)
            cover_path = manga_dir / ".covers" / "vol_001.jpg"
            _save_img(cover_path, (100, 150), (20, 40, 60))

            meta = MangaMetadata(
                title="OrgManga",
                slug="orgmanga",
                url="https://mangaworld.example/manga/1/orgmanga",
                volumes=[
                    VolumeMeta(
                        name="Volume 01",
                        number=1,
                        cover_file=".covers/vol_001.jpg",
                        chapters=[
                            ChapterMeta(index=1, title="Cap 1", url="/r/1"),
                            ChapterMeta(index=2, title="Cap 2", url="/r/2"),
                        ],
                    ),
                    VolumeMeta(
                        name="Volume 02",
                        number=2,
                        chapters=[
                            ChapterMeta(index=3, title="Cap 3", url="/r/3"),
                            ChapterMeta(index=4, title="Cap 4", url="/r/4"),
                        ],
                    ),
                ],
            )
            save_metadata(manga_dir, meta)

            config = BundlerConfig(
                output_format="cbz", offline=True, organize_volumes=True
            )
            result = bundle_manga(manga_dir, config)
            self.assertEqual(len(result.created_files), 3)
            for rel in (
                "Volume 01/Chapter 1",
                "Volume 01/Chapter 2",
                "Volume 01/00 - Copertina.jpg",
                "Volume 02/Chapter 3",
                "Volume 02/Chapter 4",
                "Capitoli Extra/Chapter 5",
            ):
                self.assertTrue((manga_dir / rel).exists(), f"Missing {rel}")
            self.assertFalse((manga_dir / "Chapter 1").exists())
            self.assertEqual(organize_chapters_into_volumes(manga_dir, meta), 0)


if __name__ == "__main__":
    unittest.main()
