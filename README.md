# MangaWorld Downloader

> A Python-based tool for downloading and organizing manga content from MangaWorld.

![Demo](https://github.com/Lysagxra/MangaWorldDownloader/blob/a8dca98cb0fece9d7eab672ea30fea5ab50bcf34/assets/demo.gif)

## Features

- Downloads multiple chapters concurrently.
- Downloads chapters by volume (if available).
- Supports [batch downloading](https://github.com/Lysagxra/MangaWorldDownloader?tab=readme-ov-file#batch-download) via a list of URLs.
- Supports downloading a [specified range of chapters](https://github.com/Lysagxra/MangaWorldDownloader?tab=readme-ov-file#single-manga-download).
- Supports the [generation of PDF and CBZ files](https://github.com/Lysagxra/MangaWorldDownloader?tab=readme-ov-file#comic-files-generation) from the downloaded chapters.
- Track and display download progress.
- Organize and format manga chapters.

## Dependencies

- Python 3
- `aiohttp` - for asynchronous HTTP requests
- `requests` - for HTTP requests
- `beautifulsoup4` (bs4) - for HTML parsing
- `Pillow` - for image processing
- `rich` - for progress display in terminal

<details>

<summary>Show directory structure</summary>

```
project-root/
├── helpers/
│ ├── config.py          # Manages constants and settings used across the project
│ ├── download_utils.py  # Utilities for managing the download process
│ ├── file_utils.py      # Utilities for managing file operations
│ ├── format_utils.py    # Functions for formatting manga data
│ ├── general_utils.py   # Miscellaneous utility functions
│ ├── pdf_generator.py   # Tools for generating PDF files from manga chapters
│ └── progress_utils.py  # Utilities for tracking and displaying progress
├── manga_downloader.py  # Core functionality for managing manga downloads
├── main.py              # Main script to run the downloader
└── URLs.txt             # Text file containing manga URLs
```

</details>

## Installation

1. Clone the repository:

```bash
git clone https://github.com/Lysagxra/MangaWorldDownloader.git
```
   
2. Navigate to the project directory: 

```bash
cd MangaWorldDownloader
```

3. Install the required dependencies:

```bash
pip install -r requirements.txt
```

## Single Manga Download

To download a single manga, you can use the `manga_downloader.py` script.

### Usage

Run the script followed by the manga URL you want to download:

```bash
python3 manga_downloader.py <manga_url> [--start <start_index>] [--end <end_index>] [--volume]
```

- `<manga_url>`: The URL of the manga.
- `--start <start_index>`: The starting chapter (or volume) number (optional).
- `--end <end_index>`: The ending chapter (or volume) number (optional).
- `--volume --v`: Enable download by volume (optional).

### Example

```bash
python3 manga_downloader.py https://www.mangaworld.ac/manga/2754/sayonara-eri
```

### Examples

To download all chapters:
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison
```

To download a specific range of chapters (e.g., chapters 5 to 10):
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --start 5 --end 10
```

To download chapters starting from a specific chapter:
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --start 5
```
In this case, the script will download all chapters starting from the `--start` chapter to the last chapter.

To download chapters up to a certain chapter:
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --end 10
```
In this case, the script will download all chapters starting from the first chapter to the `--end` chapter.

### Download chapters by volume

To download chapters by volume (if available) you can use the `--volume` argument from the command line to enable this functionality and select volume(s) to retrive:
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --volume
```

To download a specific range of volumes (e.g., volumes 5 to 10):
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --volume --start 5 --end 10
```

To download chapters starting from a specific volume:
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --volume --start 5
```
In this case, the script will download all volumes starting from the `--start` volume to the last volume.

To download chapters up to a certain volume:
```bash
python3 manga_downloader.py https://www.mangaworld.cx/manga/2472/soloist-of-the-prison --volume --end 10
```
In this case, the script will download all volumes starting from the first volume to the `--end` volume.

## Batch Download

### Usage

1. Create a `URLs.txt` file in the project root and list the manga URLs you want to download.

- Example of `URLs.txt`:

```
https://www.mangaworld.ac/manga/2754/sayonara-eri
https://www.mangaworld.ac/manga/2378/bibliomania
https://www.mangaworld.ac/manga/2472/soloist-of-the-prison
```

- Ensure that each URL is on its own line without any extra spaces.
- You can add as many URLs as you need, following the same format.

2. Run the main script via the command line:

```bash
python3 main.py
```

The downloaded files will be saved in the `Downloads` directory.

## Comic File Generation

This tool includes a feature to generate comic files from downloaded manga chapters. Supported formats are PDF and CBZ.
You can use the `--format` argument from the command line to select the desired output format.

### Usage

To generate PDF files for the downloaded manga, run the following command:

```bash
python3 main.py --format pdf
```

This will create PDF files for each chapter and save them in the specified output directory. The generated PDFs maintain the original quality of the downloaded images and are optimized for readability.

## Smart Bundler (EPUB 3 / Streaming PDF / CBZ)

The Smart Bundler allows you to convert downloaded manga chapters into optimized comic formats: **EPUB 3**, **Streaming PDF**, and **CBZ**. It features automatic layout detection, metadata integration, and size optimization for e-readers.

### Features

- **Pure-Python O(1)-memory Streaming PDF**: Generates PDFs with chapter Outlines and JPEG passthrough without loading entire files into memory.
- **EPUB 3 Fixed-Layout**: Includes Table of Contents (TOC), RTL/LTR support, volume covers, and is compatible with Google Play Books (images capped at <= 3200px).
- **CBZ Generation**: Uses `ZIP_STORED` compression and includes a `ComicInfo.xml` file for metadata.
- **Automatic Metadata Lookup**: Fetches and caches MangaWorld `metadata.json` for accurate volume mapping. Supports `--offline` mode and `--refresh-metadata` to force updates.
- **Smart Layout Detection**: Automatically detects and handles:
  - *Manga*: Double-page spread RTL splitting.
  - *Webtoon/Manhwa*: Vertical stitching with gutter-aware slicing.
- **E-Reader Presets**: Optional `--ereader [generic|kindle|kobo|color]` presets (defaults to maximum original quality).
- **Size Management**: `--max-size-mb` and `--play-books` flags ensure files stay under Google Play Books' 100 MB limit (capped at 95 MB), splitting cleanly on chapter boundaries.

### Integrated Usage with `manga_downloader.py`

You can bundle chapters directly during the download process using the `--bundle` flag.

**Download and create an EPUB 3 optimized for Google Play Books (pass `-f pdf` for PDF):**
```bash
python3 manga_downloader.py <manga_url> --bundle --play-books
```

### Standalone Usage with `bundle_manga.py`

Use `bundle_manga.py` to bundle already-downloaded manga folders into EPUB 3, PDF, or CBZ files:

```bash
python3 bundle_manga.py <target_folder> [options]
```

**Examples:**

- Convert a manga folder into EPUB 3 volumes:
  ```bash
  python3 bundle_manga.py "Downloads/<Manga Name>" -f epub
  ```
- Bundle a manga or vertical webtoon for Google Play Books (EPUB 3, auto-split under 95 MB):
  ```bash
  python3 bundle_manga.py "Downloads/<Webtoon Name>" --play-books
  ```
- Generate high-quality streaming PDF volumes:
  ```bash
  python3 bundle_manga.py "Downloads/<Manga Name>" -f pdf
  ```
- Batch convert every manga inside `Downloads`:
  ```bash
  python3 bundle_manga.py Downloads --all -f epub
  ```

### Key CLI Flags

| Flag | Description |
| :--- | :--- |
| `-f`, `--format` | Output format: `epub`, `pdf`, or `cbz`. |
| `--play-books` | Optimizes output for Google Play Books (95 MB cap, image resizing). |
| `--group-by` | Groups chapters by volume or chapter. |
| `--chapters-per-volume` | Manually defines how many chapters constitute a volume. |
| `--max-size-mb` | Maximum file size in MB before splitting. |
| `--layout` | Forces layout type: `manga`, `webtoon`, or `auto`. |
| `--spread-mode` | Controls double-page spread handling (e.g., `split`, `keep`). |
| `--direction` | Text/image direction: `rtl` or `ltr`. |
| `--webtoon-ratio` | Aspect ratio for webtoon slicing. |
| `--quality` | JPEG quality level (1-100). |
| `--lossless` | Uses lossless compression where possible. |
| `--ereader` | Preset for specific devices: `generic`, `kindle`, `kobo`, `color`. |
| `--url` | Manga URL to fetch metadata if not cached. |
| `--organize-volumes` | Move flat chapter folders into `Volume` subfolders before bundling (`bundle_manga.py`). |
| `--refresh-metadata` | Forces re-download of `metadata.json`. |
| `--offline` | Uses only cached metadata, no network requests. |
| `--no-covers` | Skips generation of volume/manga covers. |
| `-o`, `--output-dir` | Custom output directory for bundled files. |
| `--overwrite` | Overwrites existing bundle files if they exist. |

## Logging

The application logs any issues encountered during the download process in a file named `session.log`. Check this file for any URLs that may have been blocked or had errors.
