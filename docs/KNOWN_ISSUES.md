# Known issues

State as of 2026-12-07. Several items are intended behaviour.

## Data or quality can be lost

- A `.partial` archive is not retried automatically; rename it back. Its extracted files are processed as usual.
- Any genuine 1200x630 `.jpg`, `.png` or `.webp` is deleted.
- A GIF's pause on its last frame is shortened in the WebM.
- A truncated GIF, or a truncated video whose container states no duration, is still converted and deleted if unchanged for 60 s. Do not run while something is writing to the folder.
- WebP and JPEG sources are re-compressed lossily and the original is deleted.
- Transparency is flattened onto white.
- Colours outside sRGB are clipped when a wide-gamut profile is converted.
- A converted file is kept even if it is larger than the original.
- Video conversion is lossy, capped at 2560x1440, and downmixes audio to stereo.

## Robustness

- Skipped files (animated, recently modified, with subtitles) count as failed in the report, which turns red.
- Deleted placeholder and corrupt images are not counted in the report.
- An archive whose own name is not valid UTF-8 is printed before names are sanitised, which would likely stop the run with `UnicodeEncodeError`.
- A failed rename in `sanitize_filenames` is not caught and stops the run.
- ffmpeg has no timeout.
- A run killed mid-conversion can leave an empty or partial output next to the original; the next run then writes to a `_2` name.
- `send_discord_report` catches only `URLError`/`HTTPError`; a malformed webhook URL raises.
- The placeholder check skips `.jpeg`.

## Naming

- Romaji readings can be wrong, especially for people, characters and invented words.
- Kanji-only names are not transliterated.
- Chinese names mixing characters with Latin letters or digits get Japanese readings.
- Other non-Latin scripts are not transliterated. In names that also contain Latin text they are dropped; `gdlc_renames.tsv` keeps the old name.
- Folder names are not renamed.

## Not yet verified

- The Docker image has not been built with the current `Dockerfile` and requirements.
- Truncation detection, colour profiles, BMP and video conversion were checked on generated files with `libvips` 8.18 and `ffmpeg` 9.1 on Windows. The Docker image uses an older `ffmpeg` (Debian bookworm).
- Archive extraction has not been run with real `7zz` since the changes.
- Images and renaming were run on Windows with real `libvips` and `cutlet`, but with a stand-in for `mojimoji`.

## Project

- Tests fake `pyvips`, `cutlet`, `7zz` and `ffmpeg`; there is no end-to-end test.
- Dependencies unpinned.
