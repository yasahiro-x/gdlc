# Converting .cbz pages to AVIF

Approved 2026-12-22.

**Why:** comics are images too, but `.cbz` files are currently ignored, so they get none of the space saving.

**Goal:** every `.cbz` under the target folder has its convertible pages replaced by AVIF, in place, under the same name.

**Not included:** `.cbr`/`.cb7`, an on/off switch, renaming comics or pages, removing placeholder pages.

## Approaches

| Approach | Trade-off |
|---|---|
| **One comic at a time through a temp folder (chosen)** | Reuses the image converter and its limits; needs temp space for one comic |
| Extract like `.zip`, repack at the end | Pages would pass through placeholder deletion and renaming, which can remove or reorder them |
| Convert in memory | The encoder works on file paths and would need rewriting |

## Behaviour

1. Skip comics changed in the last 60 s, and those without convertible pages. Pages are chosen by extension; macOS `._*` files are not pages.
2. Extract pages to a temp folder outside `/data`, named by position in the archive, so names inside the archive never reach the file system.
3. Convert them with `convert_images_to_avif`. If none convert, leave the comic alone.
4. Write a new archive to a claimed `<name>.cbz.part`. Entry order, folders, dates, other files and the archive comment are kept. Unconverted pages go in unchanged. AVIF pages are stored without compression.
5. Copy timestamps, then `os.replace` the original. A run killed earlier leaves the original and a `.part` file, which a later run deletes.

Any error leaves the original alone and counts as one failed image. Pages count as images in the report.

## Plan

1. Tests in `test_script.py`: mixed comic, second run, unreadable/pageless/recent comics, failed write, pipeline integration.
2. `convert_comic` in `script.py`, called by `process_folder` after the image stage.
3. README, architecture, known issues, the `CLAUDE.md` overwrite rule, and a `.cbz` in the CI smoke test.
