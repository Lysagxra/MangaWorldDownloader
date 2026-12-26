"""Configuration module for managing constants used across the project.

These configurations aim to improve modularity and readability by consolidating settings
into a single location.
"""

from argparse import ArgumentParser, Namespace

import requests
from PIL import ImageFile

from .version import get_version_string

# ============================
# Paths and Files
# ============================
DOWNLOAD_FOLDER = "Downloads"  # The folder where downloaded files will be stored.
URLS_FILE = "URLs.txt"  # The file containing the list of URLs to process.
SESSION_LOG = "session.log"  # The file used to log errors.

# ============================
# Regex Patterns
# ============================
FIRST_PAGE_SUFFIX_REGEX = r"1\.(png|gif|jpg)$"
MANGA_TYPE_REGEX = r'"typeT":\s*"([^"]*)"'
COOKIE_REGEX = r'document\.cookie="([^;]+)'
LINK_REGEX = r'location\.href="([^"]+)"'
URL_FILENAME_REGEX = r"[^/]+\.[^/]+$"

# ============================
# Download Settings
# ============================
TASK_COLOR = "cyan"  # Color used for task-related output in the terminal.
MAX_WORKERS = 4  # Maximum number of concurrent workers.
CHUNK_SIZE = 16 * 1024  # Size of data chunks (bytes) to be processed at a time.
TIMEOUT = 20  # Timeout value (seconds) for HTTP requests.
MAX_RETRIES = 30  # Maximum number of retries for failed HTTP requests.
WAIT_TIME_RETRIES = 10  # Number of seconds to wait between retries.
NUM_URL_PATH_PARTS = 3  # Number of path segments to validate the initial URL.

# Manga types that behave like classic Manga (same pagination).
MANGA_LIKE = {"Manga", "Oneshot", "Doujinshi", "Manhua"}

# ============================
# Image Download Settings
# ============================
# List of supported image extensions for download.
PAGE_EXTENSIONS = [".jpg", ".jpeg", ".JPG", ".JPEG", ".png", ".gif", ".webp"]

# List of supported image extensions for PDF generation.
IMAGE_FORMATS_FOR_PDF = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

# Allow loading of truncated images.
ImageFile.LOAD_TRUNCATED_IMAGES = True

# ============================
# HTTP / Network
# ============================
# Create a new session object to persist across requests
SESSION = requests.Session()

# HTTP status codes
HTTP_STATUS_OK = 200

# Headers used for general HTTP requests, mimicking a browser user agent
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/117.0"
    ),
    "Connection": "keep-alive",
}

FETCH_HEADERS = {
    **HEADERS,
    "Accept-Encoding": "gzip, deflate",
}


# ============================
# Argument Parsing
# ============================
def add_common_arguments(parser: ArgumentParser) -> None:
    """Add arguments shared across parsers."""
    parser.add_argument(
        "-f",
        "--format",
        choices=["pdf", "cbz", "epub"],
        default=None,
        help="Output format for downloaded manga.",
    )
    parser.add_argument(
        "-v",
        "--volume",
        action="store_true",
        help="Specify a volume to download (use 'all' to get all volumes).",
    )
    add_bundler_arguments(parser, standalone=False)
    parser.add_argument(
        "--version",
        action="version",
        version=get_version_string(),
        help="Show program's version and exit.",
    )


def add_bundler_arguments(parser: ArgumentParser, *, standalone: bool = False) -> None:
    """Add arguments for bundling and e-reader optimization."""
    if not standalone:
        parser.add_argument(
            "--bundle",
            action="store_true",
            help=(
                "Bundle downloaded chapters into volume/e-reader files using "
                "metadata and smart layout handling."
            ),
        )

    parser.add_argument(
        "--play-books",
        action="store_true",
        help=(
            "Google Play Books preset (caps files at 95 MB and images at "
            "3200px, defaults to EPUB 3)."
        ),
    )
    parser.add_argument(
        "--group-by",
        choices=["auto", "volume", "chapters", "single", "chapter"],
        default="auto",
        help="How to group chapters into output files.",
    )
    parser.add_argument(
        "--chapters-per-volume",
        type=int,
        default=None,
        help="Number of chapters per file when grouping by chapters.",
    )
    parser.add_argument(
        "--max-size-mb",
        type=float,
        default=None,
        help="Maximum file size in MB; splits on chapter boundaries.",
    )
    parser.add_argument(
        "--layout",
        choices=["auto", "manga", "webtoon"],
        default="auto",
        help="Force manga or vertical webtoon layout detection.",
    )
    parser.add_argument(
        "--spread-mode",
        choices=["auto", "split", "rotate", "both", "keep"],
        default="auto",
        help="How to handle double-page horizontal spreads in manga.",
    )
    parser.add_argument(
        "--direction",
        choices=["auto", "rtl", "ltr"],
        default="auto",
        help="Reading direction override.",
    )
    parser.add_argument(
        "--webtoon-ratio",
        type=float,
        default=1.6,
        help="Target height/width ratio when slicing vertical webtoons (default: 1.6).",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=92,
        help="JPEG quality (1-100) for processed/sliced images (default: 92).",
    )
    parser.add_argument(
        "--lossless",
        action="store_true",
        help="Encode processed/sliced images as lossless PNG instead of JPEG.",
    )
    parser.add_argument(
        "--ereader",
        nargs="?",
        const="generic",
        default=None,
        choices=["generic", "kindle", "kobo", "color"],
        help=(
            "Enable e-reader optimization (margin trim, resize, "
            "grayscale unless 'color')."
        ),
    )

    if standalone:
        parser.add_argument(
            "--url",
            type=str,
            default=None,
            help="Explicit MangaWorld URL for metadata lookup.",
        )
        parser.add_argument(
            "--organize-volumes",
            action="store_true",
            help=(
                "Move flat chapter folders into Volume subfolders using "
                "MangaWorld metadata before bundling."
            ),
        )

    parser.add_argument(
        "--refresh-metadata",
        action="store_true",
        help="Re-fetch metadata.json from MangaWorld even if cached.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable network lookups for metadata and covers.",
    )
    parser.add_argument(
        "--no-covers",
        action="store_true",
        help="Do not download or embed volume/series cover images.",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=str,
        default=None,
        help="Directory where generated files are saved.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help=(
            "Overwrite existing downloaded chapters/pages and output files "
            "instead of skipping them."
        ),
    )


def setup_parser(
    *,
    include_url: bool = False,
    include_filters: bool = False,
) -> ArgumentParser:
    """Set up parser with optional argument groups."""
    parser = ArgumentParser(description="Command-line arguments.")

    if include_url:
        parser.add_argument("url", type=str, help="The URL to process")

    if include_filters:
        parser.add_argument(
            "--start",
            type=int,
            default=None,
            help="The starting chapter number.",
        )
        parser.add_argument(
            "--end",
            type=int,
            default=None,
            help="The ending chapter number.",
        )

    add_common_arguments(parser)
    return parser


def parse_arguments(*, common_only: bool = False) -> Namespace:
    """Full argument parser (including URL, filters, and common)."""
    parser = (
        setup_parser()
        if common_only
        else setup_parser(include_url=True, include_filters=True)
    )
    return parser.parse_args()
