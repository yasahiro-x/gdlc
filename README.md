# gdlc

A one-shot batch job that shrinks a media collection **in place**. It extracts archives, removes placeholder and corrupt images (including corrupt `.avif` files already there), converts images to AVIF and videos to WebM (AV1 + Opus), tidies filenames (Japanese to romaji), deletes `.part` files and empty folders, and can post a summary to Discord.

> **Warning: this is destructive.** Originals and archives are deleted after processing, and image conversion is lossy. Run it only on files you have a backup of. See [Known issues](docs/KNOWN_ISSUES.md).

## Quick start

Pull the image that GitHub Actions publishes (64-bit x86 only):

```powershell
docker pull ghcr.io/yasahiro-x/gdlc:latest
```

Then use `ghcr.io/yasahiro-x/gdlc` in place of `gdlc` in the commands below. If the package is private, run `docker login ghcr.io` first, with a GitHub token that has `read:packages`.

The workflow ([docker.yml](.github/workflows/docker.yml)) tests, builds and publishes on each push to `main` that changes the code or build files, and can be started by hand from the Actions tab.

Or build it yourself:

```powershell
docker build -t gdlc .
```

Run it against a folder, which is mounted at `/data`:

```powershell
docker run --rm -v "D:\path\to\media:/data" gdlc
```

With a Discord report:

```powershell
docker run --rm -v "D:\path\to\media:/data" -e DISCORD_WEBHOOK_URL="<webhook url>" gdlc
```

To rebuild with the newest dependencies, bypass the cached pip layer (bash syntax):

```bash
docker build --build-arg CACHEBUST=$(date +%s) -t gdlc .
```

## Configuration

There are no command-line arguments.

| Setting | How | Default |
|---|---|---|
| Target folder | `curdir` in `script.py` | `/data` |
| Discord report | `DISCORD_WEBHOOK_URL` env var | unset (report skipped) |
| AVIF quality | `AVIF_QUALITY` constant | 55 |
| Image worker threads | `WORKERS` constant | Logical processors minus 2, at least 1; fewer images encode at once if memory is short |
| libvips threads per operation | `VIPS_CONCURRENCY` env var | `1` |

## What it does to your files

| Input | Result | Original |
|---|---|---|
| `.zip`, `.7z` | Extracted into a new folder named after the archive | Deleted if extracted cleanly; kept as `.partial` if there were errors |
| `.jpg`, `.png`, `.webp` exactly 1200x630 | Treated as placeholders | Deleted |
| `.jpg`, `.png`, `.webp` in an unrecognised format, older than 60 s | Treated as corrupt | Deleted |
| `.jpg`, `.jpeg`, `.png`, `.webp`, `.tif`, `.tiff`, `.bmp` | AVIF, quality 55, full colour | Deleted |
| `.cbz` | Same name, with its `.jpg`, `.jpeg`, `.png`, `.webp`, `.tif`, `.tiff` and `.bmp` pages converted to AVIF | Replaced once the new archive is complete |
| Animated WebP or PNG, multi-page TIFF | Not converted | Kept |
| Image wider or taller than 16384 px | Not converted (libvips heifsave limit) | Kept |
| `.gif`, `.avi`, `.m4v`, `.mp4`, `.mov`, `.mkv`, `.wmv`, `.flv`, `.mpg`, `.mpeg`, `.3gp` | WebM, fitted within 2560x1440 | Deleted |
| `.avif`, `.webp`, `.webm` | Renamed | Content unchanged |
| Corrupt `.avif` (cut off, damaged or not an image), older than 60 s | Checked at the end of the run | Deleted |
| `.part` (unfinished downloads), older than 60 s | Deleted | |
| Empty folders | Removed | |

- Your comic reader must support AVIF to open converted `.cbz` files.
- Inside a `.cbz`, page order, folders and other files (such as `ComicInfo.xml`) are kept, nothing is deleted or tidied, and pages that can't be converted stay as they are.
- Other types (`.heic`, `.jxl`, `.ts`, `.rar`, `.cbr` and so on) are left alone.
- Existing `.avif` and `.webm` files are not re-encoded.
- Images, comics and videos changed in the last 60 s are skipped until a later run.
- Videos with subtitles are not converted. All audio tracks are kept, downmixed to stereo.
- Embedded colour profiles are applied (converted to sRGB) before metadata is removed.
- Image conversion applies EXIF rotation, converts to sRGB, flattens transparency onto white and strips metadata.
- Apart from converted `.cbz` files, nothing is overwritten, including names differing only in letter case: if a name is taken, the new file or folder gets `_2`, `_3` and so on.

## Order of work

Archives are extracted first, across the whole target folder. Then each top-level folder, with everything nested in it, is taken through all remaining steps before the next one starts. Files directly in the target folder come last. If a run is interrupted, the folders already done are completely finished.

## Progress

While images and videos convert, a line like this is added to the log every 30 seconds, and once when the stage ends. It covers the current top-level folder; a `Folder 3/40` heading shows how far the whole run is:

```
Images [############--------]  60%  1008/1680 | 0:09:12 elapsed, 0:06:08 left | 2 not converted
```

"Not converted" counts failures and deliberate skips. The time left is estimated from the file count, so it is rough when file sizes differ a lot. Per-file messages are still printed.

## Renaming

| Before | After |
|---|---|
| `art p1.webp` | `art_01.webp` |
| `book 1 of 34.webp` | `book_01_of_34.webp` |
| `東京の夜.webp` | `Tokyo_no_yoru.webp` |
| `東京_01.webp` | `Tokyo_01.webp` |
| `東京.webp` | unchanged (kanji only) |

Japanese names are transliterated if they contain kana, or kanji mixed with Latin letters or digits. Readings can be wrong, especially for names. Every rename is appended to `gdlc_renames.tsv` in the target folder (old path, tab, new path).

## Migrating an existing collection

Existing `.webp` files are converted to AVIF. On a 1680-image test set this reduced 392 MB to 167 MB (measured with half-colour AVIF; full colour, the current setting, was about 2 points of the original size larger in sampling). It took about 25 minutes on Windows with 8 workers. See [Image quality](docs/QUALITY.md) before deleting your backup.

## Running without Docker

You need Python 3.10 to 3.12, `pip install -r requirements.txt`, and `ffmpeg` (with `libsvtav1`, ideally SVT-AV1 4.x as in the image, and `libopus`) and `7zz` on `PATH`. Edit `curdir` first. Newer Python versions may need a C++ compiler to install `mojimoji`, a dependency of `cutlet`.

## Tests

No extra dependencies needed, because the converters and `cutlet` are faked:

```powershell
python -m unittest
```

## More

- [Architecture](docs/ARCHITECTURE.md): pipeline, functions and design decisions
- [Image quality](docs/QUALITY.md): how the AVIF setting was chosen
- [Known issues](docs/KNOWN_ISSUES.md): risks, limitations and what is untested
