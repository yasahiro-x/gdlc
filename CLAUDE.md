# CLAUDE.md

gdlc is a one-file, destructive, in-place media converter run in Docker against `/data`. All logic is in `script.py`.

## Docs

- `README.md`: usage and effect on files
- `docs/ARCHITECTURE.md`: pipeline, behaviour per stage, deliberate choices
- `docs/QUALITY.md`: how the AVIF setting was chosen. Re-measure before changing it.
- `docs/KNOWN_ISSUES.md`: risks, limitations and what is unverified. Read before changing file handling.

Update these when behaviour changes.

## Commands

- Build: `docker build -t gdlc .`
- Run: `docker run --rm -v "<folder>:/data" gdlc`
- Test: `python -m unittest` (`pyvips`, `cutlet`, `7zz` and `ffmpeg` are faked)
- CI: `.github/workflows/docker.yml` runs the tests, builds the image, smoke tests it with the real tools and publishes to `ghcr.io/yasahiro-x/gdlc`. No linter.

## Rules

- The script deletes files. Never run it against real data; test on a temporary copy.
- Never delete or overwrite a file or folder the script did not create in this run. Create output paths with `_claim_path`. The one exception: `convert_comic` replaces a `.cbz` with its finished converted copy (`os.replace`).
- Delete an original only after its replacement has been written successfully.
- One bad file must not abort the batch: catch, log, continue.
- Compare filenames ignoring case; media folders are often Windows drives.
- Subprocesses must not read stdin (`stdin=DEVNULL` or `-nostdin`).
- Keep `VIPS_CONCURRENCY` set before `import pyvips`.
- Release pyvips images before deleting their source file (Windows).
- The archive tool is `7zz`, not `7z`.
- Keep the Docker base on Python 3.12 until `mojimoji` ships wheels for newer versions.

## Style

- Standard library plus `pyvips` and `cutlet` (with `unidic-lite`) only.
- Type hints and a docstring per function; comments explain why.
- Stage functions return counts or `(old_size, new_size)` pairs, which feed the Discord report. A new stat needs changes in both `__main__` and `send_discord_report`.
- Logging is plain `print`.
