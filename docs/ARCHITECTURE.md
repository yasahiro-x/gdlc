# Architecture

Everything lives in `script.py`. The `__main__` block extracts archives across `curdir` (`/data`), then `process_folders` runs stages 2 to 8 on one folder at a time.

## Files

| File | Purpose |
|---|---|
| `script.py` | The whole pipeline |
| `test_script.py` | Tests for file safety and renaming |
| `Dockerfile` | `python:3.12-slim-bookworm` plus `ffmpeg` and `7zip` (binary name `7zz`) |
| `requirements.txt` | `pyvips[binary]` (bundles libvips), `cutlet`, `unidic-lite`; all unpinned |

## Pipeline

| # | Stage | Function | Concurrency |
|---|---|---|---|
| 1 | Extract archives | `unzip_files` | sequential |
| 2 | Fix non-UTF-8 names | `sanitize_filenames` | sequential |
| 2b | Delete `.part` files | `delete_part_files` | sequential |
| 3 | Index images | `build_file_index` | single walk |
| 4 | Delete placeholders and corrupt images | `delete_image_files_of_specific_dimensions` | thread pool, then suspects one at a time |
| 5 | Images to AVIF | `convert_images_to_avif` | thread pool |
| 5b | `.cbz` pages to AVIF | `convert_comic` | one comic at a time, pages in the thread pool |
| 6 | Videos to WebM | `convert_and_delete_to_webm` | one file at a time |
| 7 | Rename `.avif`/`.webp`/`.webm` | `rename_media_files` | sequential |
| 8 | Remove empty folders | `delete_empty_folders` | sequential, deepest first |
| 8b | Delete corrupt `.avif` files | `delete_corrupt_avifs` | thread pool, then suspects one at a time |
| 9 | Summary and Discord report | `send_discord_report` | |

Stages 1, 8b and 9 run once. Stages 2 to 8 (`process_folder`) run in full for each top-level folder, including everything nested in it, before the next one starts:

- Top-level names are sanitised once before the loop, because stage 2 does not rename the folder it is given.
- Folders go in natural sort order. Symlinked folders are skipped.
- Files directly in `curdir` are the last group. It is not recursive, so files that were skipped in a subfolder are not tried twice, and it has no stage 2 (already done) or 8.
- An unexpected error ends only that folder's stages. It is logged and counted as `folders_failed`, which turns the report red. Totals are added stage by stage, so finished stages still count.
- Image workers idle while a folder's last images and its videos finish. That is the price of finishing folders one by one.

The order matters:

- Extraction runs first so extracted files go through every later stage. The archive list is built once, so an archive inside an archive waits for the next run.
- Name sanitising runs after extraction, to catch bad names that came out of archives, and before the image and video stages, which would crash on them.
- `.part` files are deleted before the media stages, so a folder holding only those is removed in stage 8. Ones changed in the last 60 s are skipped.
- Stage 4 removes deleted entries from the list it is given (in place), so stage 5 never sees them. It opens images in the thread pool; ones that fail go through `_delete_if_corrupt`, which stage 8b shares.
- Stage 8b runs last, over all of `curdir`, and fully decodes every `.avif`, new or old. It deletes only on errors that prove missing or damaged data (`_CORRUPT_AVIF_ERRORS`, or an unknown format).
- `_delete_if_corrupt` opens a suspect again, one file at a time, because libvips' error text is shared by all threads. It reads the file in Python first, because libvips reports a locked file as an unknown format. An unknown format with an `ftyp` box (HEIF/AVIF) or a BMP signature is kept: the bundled libvips can't open every valid one.
- Renaming runs after conversion. It includes `.webp` for animations that were not converted.

## Output safety

`_claim_path` atomically creates a new empty file or folder, adding `_2`, `_3` and so on if the name is taken. Every conversion and extraction writes only to a claimed path, so cleanup after a failure removes only what this run created. An original is deleted as the last step that can fail. A `.cbz` keeps its name, so its finished copy replaces it in one step (`os.replace`) instead.

## Archive extraction

Runs `7zz x -aoa -mtc <file> -o<new folder>`.

| Outcome | Output folder | Archive |
|---|---|---|
| Exit 0, or 1 (warning) | kept | deleted |
| Exit 2 or higher, folder not empty | kept | renamed to `<name>.partial` |
| Exit 2 or higher, folder empty | removed | kept |
| Password prompt | removed | kept |
| Timeout (600 s) or `OSError` | removed | kept |

## Image cleanup

Checks `.jpg`, `.png` and `.webp` only. An image is deleted if it is exactly 1200x630, or if libvips says it "is not a known file format" and it was last modified more than 60 s ago. Other read errors leave the file alone.

## Image conversion

`convert_single_image`:

0. `_recently_modified` skips files changed in the last 60 s.
1. `_load_image` opens the file, failing on truncated data. BMP is decoded by `ffmpeg` first, because the bundled libvips cannot read it; before encoding, only `ffprobe` reads a BMP's size, so it is decoded once.
2. `_is_animated` skips multi-frame images (libvips page count, or the APNG `acTL` chunk). Skips count as failed in the report.
   Images wider or taller than 16384 px are skipped the same way: libvips `heifsave` refuses them ("image too large") whatever the encoder, and cannot write AVIF grids.
3. EXIF rotation, ICC profile applied (`icc_transform`), sRGB, flatten onto white.
4. `heifsave`: AV1, quality `AVIF_QUALITY`, 8-bit, 4:4:4 (`subsample_mode="off"`), metadata stripped.
5. Release the image (Windows cannot delete an open file), copy timestamps, delete the original.

Steps 3 and 4 run in an encoder process (`script.py --encode-worker`), one per worker thread, which takes one JSON `[source, target]` line per image on stdin and answers with one JSON line. Reusing it saves starting Python and libvips for every image. One process encoding image after image used to grow until the kernel killed it (repeating a 100-image batch passed 9 GiB), so after each image the encoder returns freed memory to the system (`malloc_trim`) and exits if it still holds more than 200 MiB (`_WORKER_MAX_RSS`, the base of the per-image memory estimate). Where it cannot read its memory use (no `/proc`), it exits after every image. A thread that must wait for memory stops its idle encoder first, because no reservation covers it, and all encoders are stopped when the image stage ends. A failed or killed encoder counts as a failed image and the run continues; the next image starts a new one.

### Memory budget

Encoding memory grows with pixel count, so a fixed worker count either wastes cores or runs out of memory. At the start of the stage (so once per folder) the budget is set to 75% of `MemAvailable` plus the part of the ZFS cache that can be released (`size` minus `c_min` in `arcstats`). `_reserve` makes each worker wait until its image's estimated cost (200 MiB plus 42 bytes per pixel, which covers measured peaks from 1.4 to 60 megapixels, mostly WebP) fits. An image larger than the whole budget runs alone. Where `/proc/meminfo` does not exist (Windows), there is no limit.

## Comic conversion

`convert_comic` handles one `.cbz` at a time:

1. `_recently_modified` skips files changed in the last 60 s.
2. Pages are picked by extension (`IMAGE_EXTENSIONS`, without macOS `._` files) and extracted with `zipfile` to a temp folder outside `curdir`, so a killed run leaves no loose pages there. They are named by their position in the archive, because names inside it can clash or be invalid, and get the comic's modified time, or the 60 s check would skip them.
3. `convert_images_to_avif` converts them. If none convert, the comic is not touched, so later runs don't rewrite it.
4. Every entry is written in its original order to a claimed `<name>.cbz.part`: AVIF pages uncompressed, the rest as before. A killed run's `.part` file is deleted by stage 2b of a later run.
5. Timestamps are copied and `os.replace` swaps the new archive in.

Pages never reach the placeholder or renaming stages. They count as images in the report; a comic that fails or is skipped counts as one failed image.

## Video conversion

Recently modified files and files with subtitle streams (checked with `ffprobe`) are skipped. All non-cover-art video and all audio streams are mapped. Output shorter than the source's stated duration (by more than 0.5 s or 1%) is discarded, because `ffmpeg` exits 0 on cut-off input. GIFs are exempt: they state no length, and a long final frame would be rejected wrongly.

`libsvtav1` CRF 32, preset 4, `tune=0`, 10-bit `yuv420p10le`; `libopus` 96 kb/s stereo; scaled to fit 2560x1440 without upscaling, with even dimensions. Videos run one at a time because SVT-AV1 already uses every core (`lp=0`). A non-zero exit removes the partial output and keeps the original.

The Docker image builds SVT-AV1 and FFmpeg from source (tags in the `Dockerfile`), because Debian's packaged SVT-AV1 is several major versions behind and newer releases compress better at the same settings.

## Renaming

For each filename:

1. `_romanize`: if the name contains kana, or kanji together with ASCII letters or digits, it is NFKC-normalised and its non-ASCII runs are transliterated by `cutlet` (plain romaji, not foreign spellings).
2. Spaces become `_`.
3. Trailing `_1`, `_p1`, `_p1_`, `img1` (one or two digits) become `_01`.
4. Other characters outside `A-Za-z0-9_.` become `_`, repeated underscores collapse.
5. A trailing `1_of_34` becomes `01_of_34`, padded to the total's width (at least two digits).
6. Outer underscores are trimmed. If only the extension would be left, the original name is kept.

Within a folder, collisions with any existing name (compared ignoring case) get `_2`, `_3` and so on, in natural sort order of the original names. Each rename is appended to the single `gdlc_renames.tsv` in `curdir`, with paths relative to it. The log is opened before the move, so a file is not renamed if the log cannot be written.

## Discord report

One embed (built by `_discord_embed`). The description leads with total space saved, files converted and duration. Fields for images and videos show counts and the total size before → after (from summed bytes, not an average of per-file ratios); archives and folder errors get fields only when non-zero. Non-zero housekeeping counts go in the footer, and the timestamp shows in each reader's timezone. Zero counts are left out everywhere. Green if nothing failed, yellow if some files failed, red if a folder was stopped by an error. A custom `User-Agent` is required because Cloudflare rejects Python's default.

## Deliberate choices (keep these)

| Choice | Reason |
|---|---|
| `VIPS_CONCURRENCY=1`, set before `import pyvips` | Avoids oversubscribing the CPU on top of the thread pool |
| `pyvips.cache_set_max(0)` | Stops handles and memory piling up over thousands of files |
| `stdin=DEVNULL` / `-nostdin` for converters that could prompt | A password or overwrite prompt would hang forever |
| 7zz output decoded with `errors="replace"` | Archive names may be in legacy codepages |
| `PYTHONUNBUFFERED=1` | Live output in `docker logs` |
| `_progress`: a timer thread prints a plain line every 30 s | Readable in log viewers; keeps appearing during a long video |
| Python 3.12 base image | `mojimoji` has no prebuilt wheel for 3.13 |
