# Known issues

State as of 2026-12-07. Several items are intended behaviour.

## Data or quality can be lost

- A `.partial` archive is not retried automatically; rename it back. Its extracted files are processed as usual.
- Every `.part` file older than 60 s is deleted, including one a stopped download could have resumed.
- Any genuine 1200x630 `.jpg`, `.png` or `.webp` is deleted.
- A corrupt `.avif` is deleted even if it is only partly damaged and still shows some of the picture.
- A GIF's pause on its last frame is shortened in the WebM.
- A truncated GIF, or a truncated video whose container states no duration, is still converted and deleted if unchanged for 60 s. Do not run while something is writing to the folder.
- WebP and JPEG sources are re-compressed lossily and the original is deleted.
- A converted `.cbz` can't be read by a reader without AVIF support, and the original pages are gone.
- An AVIF page in a `.cbz` that is misnamed (e.g. `.jpg`) is compressed again.
- Transparency is flattened onto white.
- Colours outside sRGB are clipped when a wide-gamut profile is converted.
- A converted file is kept even if it is larger than the original.
- Video conversion is lossy, capped at 2560x1440, and downmixes audio to stereo.

## Robustness

- Skipped files (animated, over 16384 px, recently modified, with subtitles) count as failed in the report, which turns red.
- A `.cbz` with pages that can't be converted (animated, oversized, damaged) has those pages tried again, and counted as failed, on every run.
- A `.cbz` that is really another format (e.g. RAR), encrypted or damaged is left alone and counted as failed.
- Every run decodes every `.avif` in the folder to find corrupt ones, which takes time on a large collection. AVIF pages inside a `.cbz` are not checked.
- Corrupt `.avif` files are recognised by libvips' error texts. If those change, or the damage gives another error (some damaged headers do), the file is kept and logged.
- A folder emptied by deleting its corrupt `.avif` files is removed on the next run.
- A BMP misnamed as `.jpg`, `.png` or `.webp` is kept but can't be converted, so it counts as failed on every run.
- Each `.cbz` needs temporary space for its pages inside the container.
- Placeholder and corrupt images deleted in stage 4 are not counted in the report; corrupt `.avif` files are.
- An archive whose own name is not valid UTF-8 is printed before names are sanitised, which would likely stop the run with `UnicodeEncodeError`.
- A failed rename in `sanitize_filenames` is not caught: it ends that top-level folder's processing, or the whole run if the name is directly in the target folder.
- The exit code is 0 even if a folder was stopped by an error; check the log or the report.
- ffmpeg has no timeout.
- In the Docker image, videos or GIFs smaller than 64 pixels on a side fail to convert (the original is kept).
- The image memory budget is an estimate, read once per top-level folder. If other programs grow while a large folder converts, or an image needs more than estimated, the kernel can still kill an encoder (logged as `encoder exited -9`) or the whole run (exit code 137, nothing in the log; check `docker inspect` for `OOMKilled`).
- The budget ignores a container memory limit (`mem_limit`, `--memory`); it reads the host's available memory.
- The budget counts on the ZFS cache shrinking as fast as encodes ask for memory.
- Videos are not covered by the memory budget.
- Encoder reuse is unmeasured: if an encoder holds more than 200 MiB even after `malloc_trim`, it exits after every image, as before, and saves nothing. An idle encoder (up to 200 MiB each) is not counted in the budget while its thread reads the next image's header.
- A run killed mid-conversion can leave an empty or partial output next to the original; the next run then writes to a `_2` name.
- `send_discord_report` catches only `URLError`/`HTTPError`; a malformed webhook URL raises.
- The placeholder check skips `.jpeg`.

## Naming

- Romaji readings can be wrong, especially for people, characters and invented words.
- Kanji-only names are not transliterated.
- Chinese names mixing characters with Latin letters or digits get Japanese readings.
- Other non-Latin scripts are not transliterated. In names that also contain Latin text they are dropped; `gdlc_renames.tsv` keeps the old name.
- Folder names are not renamed.
- Neither are `.cbz` files or their pages. Page names in a legacy codepage (e.g. Shift-JIS) are rewritten as garbled UTF-8, because `zipfile` can't tell which codepage was used.

## Verification

- The CI smoke test runs the built image on generated JPG, BMP, PNG, MP4, ZIP, CBZ and Japanese-named files. It has no audio, subtitles, GIF, 7z, animated or truncated inputs, and does not check Discord.
- Truncation detection, colour profiles, audio tracks and subtitle skipping were checked with `ffmpeg` 9.1 on Windows, not with the image's older `ffmpeg` 5.1.

## Project

- Unit tests fake `pyvips`, `cutlet`, `7zz` and `ffmpeg`; only the CI smoke test uses the real tools.
- Dependencies unpinned.
