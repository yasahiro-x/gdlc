import os
import sys

# Parallelism already comes from our own ThreadPoolExecutors; without this, libvips
# additionally spins up its own per-operation thread pool (default size = CPU count)
# inside *each* worker thread, oversubscribing the CPU by up to max_workers x nproc.
# Must be set before `import pyvips` - libvips reads it once, at library init.
os.environ.setdefault("VIPS_CONCURRENCY", "1")

import ctypes
import subprocess
import time
import json
import urllib.request
import urllib.error
import csv
import unicodedata
import threading
from contextlib import contextmanager
from functools import cache
from itertools import islice
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import pyvips
import re
import shutil
import tempfile
import zipfile

curdir = Path("/data")

# Enables the end-of-run Discord summary (see send_discord_report). Optional -
# if unset, the report is skipped and the run still completes normally.
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")

# Batches can run into the thousands of files in a single process; cap the operation
# cache so it doesn't accumulate handles/memory over a long run.
pyvips.cache_set_max(0)

# All logical processors but two, so the machine stays usable. Memory can allow fewer
# image encodes at once than this, see _reserve.
WORKERS = max(1, (os.cpu_count() or 4) - 2)

PROGRESS_INTERVAL_SECONDS = 30


@cache
def _katsu():
    """The romaji converter, loaded on first use: each encode process imports this file too."""
    import cutlet
    katsu = cutlet.Cutlet()
    katsu.use_foreign_spelling = False  # plain romaji, not the English word a loanword came from
    return katsu


# Old/new names of every rename, appended to this file in the target folder.
RENAME_LOG = "gdlc_renames.tsv"


def build_file_index(path: Path, extensions: set[str], recursive: bool = True) -> dict[str, list[Path]]:
    """Single walk of path (its subfolders too if recursive), bucketing files by lowercase suffix."""
    index: dict[str, list[Path]] = defaultdict(list)
    for dirpath, _, filenames in islice(os.walk(path), None if recursive else 1):
        for name in filenames:
            ext = os.path.splitext(name)[1].lower()
            if ext in extensions:
                index[ext].append(Path(dirpath) / name)
    return index


def sanitize_filenames(path: Path, recursive: bool = True) -> int:
    """Renames files/dirs whose names contain bytes that aren't valid UTF-8 (surrogate-escaped
    by the OS on decode - common mojibake from archives extracted with the wrong codepage).
    Left alone, these crash pyvips/ffmpeg/print as soon as the name is re-encoded to UTF-8.
    path's own name is left alone; if not recursive, so is everything inside its subfolders.
    Returns the count of renamed entries."""
    count = 0
    # Bottom-up, so renaming a folder doesn't invalidate paths still to be visited.
    for dirpath, dirnames, filenames in os.walk(path, topdown=False) if recursive else islice(os.walk(path), 1):
        for name in dirnames + filenames:
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                old = Path(dirpath) / name
                fixed = name.encode("utf-8", "surrogateescape").decode("utf-8", "replace").replace("�", "_")
                new = old.with_name(fixed)
                stem, suffix = os.path.splitext(fixed) if name in filenames else (fixed, "")
                n = 2
                while new.exists():
                    new = old.with_name(f"{stem}_{n}{suffix}")
                    n += 1
                old.rename(new)
                print(f"Sanitised filename: {old} -> {new}")
                count += 1
    return count


def _claim_path(wanted: Path, directory: bool = False) -> Path:
    """Atomically creates wanted (empty file or directory), or a _2, _3... variant if that
    name is taken, so outputs never overwrite - or get cleaned up as - something that
    was already there. Safe across worker threads."""
    stem, suffix = (wanted.name, "") if directory else (wanted.stem, wanted.suffix)
    path = wanted
    n = 2
    while True:
        try:
            if directory:
                path.mkdir()
            else:
                path.touch(exist_ok=False)
            return path
        except FileExistsError:
            path = wanted.with_name(f"{stem}_{n}{suffix}")
            n += 1


def unzip_files(path: Path) -> tuple[int, int]:
    """Unzips all .zip/.7z archives recursively, skipping password-protected or
    genuinely corrupt ones. A non-fatal 7-Zip warning (exit code 1, e.g. trailing
    junk after the archive data) is not treated as a failure - the archive is still
    kept extracted, since a Warning generally means the content came out fine.
    Returns (extracted_count, skipped_count)."""
    index = build_file_index(path, {".zip", ".7z"})
    files = [f for ext_files in index.values() for f in ext_files]

    extracted = 0
    skipped = 0
    for file in files:
        out_dir = None  # only ever set to a directory created below, so safe to rmtree
        print(f"Extracting: {file}", flush=True)
        try:
            out_dir = _claim_path(file.parent / file.stem, directory=True)
            result = subprocess.run(
                ["7zz", "x", "-aoa", "-mtc", str(file), f"-o{out_dir}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                # Without this, 7zz inherits our stdin. If it hits an encrypted entry it
                # prints "Enter password" and then blocks on a read() waiting for input
                # that will never come - hanging this call forever instead of failing.
                # /dev/null gives it immediate EOF so it errors out instead of blocking.
                stdin=subprocess.DEVNULL,
                timeout=600,  # hard ceiling in case something else stalls (e.g. a huge or slow-to-read archive)
            )
            # Not text=True: archives made on Windows can store filenames in a legacy
            # codepage (not UTF-8), which 7zz echoes back verbatim in its file listing.
            # subprocess's own text-mode decoding would raise UnicodeDecodeError on that
            # and crash before we even get the result back - decode leniently ourselves.
            output = result.stdout.decode("utf-8", errors="replace").strip()
            is_password_prompt = any(
                phrase in output for phrase in ("Enter password", "Wrong password")
            )

            # Fatal (returncode >= 2) can still mean "mostly fine, a couple entries
            # corrupt" - 7zz keeps extracting past a bad entry (Data/Headers Error on
            # individual files) and only reports the archive-level exit code at the end.
            # Only treat it as a total loss if nothing actually made it to out_dir.
            has_output = any(out_dir.iterdir())

            if is_password_prompt or (result.returncode >= 2 and not has_output):
                reason = "password-protected" if is_password_prompt else f"exit code {result.returncode}"
                print(f"Skipping unreadable archive ({reason}): {file}\n{output}")
                shutil.rmtree(out_dir, ignore_errors=True)
                skipped += 1
                continue

            if result.returncode >= 2:
                # Keep what came out AND the archive (a full disk looks like this too). The new
                # suffix stops later runs re-extracting it; rename it back to retry.
                kept = _claim_path(file.with_name(f"{file.name}.partial"))
                file.replace(kept)
                print(f"Extracted with errors, archive kept as {kept}: {file} -> {out_dir}\n{output}")
                skipped += 1
                continue
            elif result.returncode == 1:
                # Warning, not a fatal error - the extraction is generally usable, so
                # keep it and just surface 7zz's warning text for visibility.
                print(f"Extracted with warning: {file} -> {out_dir}\n{output}")
            else:
                print(f"Unzipped: {file} -> {out_dir}")

            file.unlink()
            extracted += 1
        except subprocess.TimeoutExpired:
            # subprocess.run already kills the child process on timeout - nothing left
            # running, just clean up whatever it had extracted so far.
            print(f"Timed out extracting (600s): {file}")
            shutil.rmtree(out_dir, ignore_errors=True)
            skipped += 1
        except OSError as e:
            # Covers e.g. ENAMETOOLONG on mkdir/unlink for archives with very long or
            # non-standard names, or 7zz being unavailable - one bad archive shouldn't
            # abort every archive after it.
            print(f"Error extracting {file}: {e}")
            if out_dir:
                shutil.rmtree(out_dir, ignore_errors=True)
            skipped += 1
    return extracted, skipped


# Grace window before a file is converted or treated as corrupt, in case a
# concurrently-running downloader is still writing it.
_STABLE_AGE_SECONDS = 60


def _recently_modified(file: Path) -> bool:
    """True (and says so) if file changed so recently it may still be downloading."""
    age = time.time() - file.stat().st_mtime
    if age >= _STABLE_AGE_SECONDS:
        return False
    print(f"Skipping, modified {age:.0f}s ago (may still be writing): {file}")
    return True


def _delete_if_corrupt(file: Path, decode, corrupt_errors: tuple[str, ...] = ()) -> bool:
    """Deletes file if decode(its bytes) fails in a way that proves it corrupt: an unknown
    format, or an error containing one of corrupt_errors. Any other failure (locked, out of
    memory, unsupported feature) keeps it. Returns whether it was deleted.
    Must not run alongside other pyvips work: libvips' error text is shared by all threads,
    so another file's error could be taken for this one's."""
    try:
        if _recently_modified(file):
            return False
        # Read here, not in libvips: it reports a locked file as an unknown format.
        data = file.read_bytes()
        pyvips.Error("")  # creating one empties libvips' error text of earlier files' leftovers
        try:
            decode(data)
            return False
        except pyvips.Error as e:
            error = str(e)
        # Valid files the bundled libvips doesn't know: some HEIF/AVIF (e.g. animated), which
        # have an ftyp box, and misnamed BMPs.
        unsupported = data[4:8] == b"ftyp" or data[:2] == b"BM"
        unknown = "not in a known format" in error and not unsupported
        if not unknown and not any(message in error for message in corrupt_errors):
            print(f"Can't check, keeping {file}: {error}")
            return False
        file.unlink()
        print(f"Removed (corrupt): {file}")
        return True
    except Exception as e:
        print(f"Error checking {file}: {e}")
        return False


def _delete_if_placeholder(file: Path, width: int, height: int) -> bool | None:
    """Deletes file if its pixel dimensions match. Returns whether it was deleted, or None
    if libvips can't open it. The error text is not used: see _delete_if_corrupt."""
    try:
        img = pyvips.Image.new_from_file(str(file))
        size = (img.width, img.height)
        del img  # release the file handle, or Windows refuses the unlink
        if size == (width, height):
            file.unlink()
            print(f"Removed (placeholder): {file}")
            return True
    except pyvips.Error:
        return None
    except Exception as e:
        print(f"Error reading {file}: {e}")
    return False


def delete_image_files_of_specific_dimensions(
    files: list[Path], width: int = 1200, height: int = 630
) -> int:
    """Deletes image files matching exact pixel dimensions, and corrupt ones. Mutates `files` in place,
    removing deleted entries so later stages don't try to touch them.
    Returns the count of deleted files."""
    total = len(files)
    print(f"Checking {total} images for {width}x{height} placeholders...")
    count = 0
    survivors = []
    suspects = []
    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        future_to_file = {executor.submit(_delete_if_placeholder, f, width, height): f for f in files}
        for i, future in enumerate(as_completed(future_to_file), 1):
            if future.result():
                count += 1
            elif future.result() is None:
                suspects.append(future_to_file[future])
            else:
                survivors.append(future_to_file[future])
            if i % 200 == 0 or i == total:
                print(f"  ...{i}/{total} images checked")
    for file in suspects:  # one at a time, see _delete_if_corrupt
        if _delete_if_corrupt(file, lambda data: pyvips.Image.new_from_buffer(data, "")):
            count += 1
        else:
            survivors.append(file)
    files[:] = survivors  # in-place so callers' references (e.g. images[ext]) stay valid
    return count


AVIF_QUALITY = 55

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
# .ts is left out on purpose: it is just as often TypeScript source.
VIDEO_EXTENSIONS = {".gif", ".avi", ".m4v", ".mp4", ".mov", ".mkv", ".wmv", ".flv", ".mpg", ".mpeg", ".3gp"}


def _is_animated(file: Path, img: pyvips.Image) -> bool:
    """True for multi-frame images: AVIF output here is a single frame, so converting one
    would silently throw the rest away. libvips doesn't report APNG frames, so look for
    its acTL chunk, which comes before the first IDAT."""
    if img.get_typeof("n-pages") and img.get("n-pages") > 1:
        return True
    if file.suffix.lower() == ".png":
        with open(file, "rb") as f:
            f.seek(8)  # PNG signature
            while len(header := f.read(8)) == 8 and header[4:] != b"IDAT":
                if header[4:] == b"acTL":
                    return True
                f.seek(int.from_bytes(header[:4], "big") + 4, 1)  # chunk data + CRC
    return False


def _load_image(file: Path) -> pyvips.Image:
    if file.suffix.lower() != ".bmp":
        # fail_on: by default libvips pads out a cut-off image and carries on.
        return pyvips.Image.new_from_file(str(file), access="sequential", fail_on="truncated")
    # The bundled libvips has no BMP loader; let ffmpeg decode it.
    png = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(file), "-f", "image2pipe", "-c:v", "png", "-"],
        stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, check=True,
    ).stdout
    return pyvips.Image.new_from_buffer(png, "")


# Peak memory of one AVIF encode, estimated from measurements on real images.
_ENCODE_BASE_BYTES = 200 * 2**20
_ENCODE_BYTES_PER_PIXEL = 42
_MEMORY_SHARE = 0.75  # of what is available at the start; the rest is headroom for everything else

_memory = threading.Condition()
_memory_budget = float("inf")
_memory_in_use = 0


def _read_stats(path: str) -> dict[str, int]:
    """The "name ... number" lines of a /proc file, or nothing if it can't be read."""
    try:
        with open(path) as f:
            return {p[0]: int(p[-1] if p[-1].isdigit() else p[-2]) for line in f
                    if len(p := line.split()) > 1 and (p[-1].isdigit() or p[-2].isdigit())}
    except OSError:
        return {}


def _available_memory() -> float:
    """Bytes of RAM this run could use, or infinity where /proc doesn't say."""
    # shortcut: ignores a container memory limit, read the cgroup files if one is ever set
    available = _read_stats("/proc/meminfo").get("MemAvailable:")
    if available is None:
        return float("inf")
    # The ZFS cache (TrueNAS) is given back under pressure, but MemAvailable leaves it out.
    arc = _read_stats("/proc/spl/kstat/zfs/arcstats")
    return available * 1024 + max(0, arc.get("size", 0) - arc.get("c_min", 0))


@contextmanager
def _reserve(cost: int, before_waiting=None):
    """Blocks until cost bytes fit in the memory budget, calling before_waiting first if it
    has to wait. An image too big for the whole budget still runs, alone."""
    global _memory_in_use
    with _memory:
        fits = lambda: _memory_in_use == 0 or _memory_in_use + cost <= _memory_budget
        if not fits() and before_waiting:
            before_waiting()
        _memory.wait_for(fits)
        _memory_in_use += cost
    try:
        yield
    finally:
        with _memory:
            _memory_in_use -= cost
            _memory.notify_all()


def _encode(source: Path, target: Path):
    """Decodes source and writes it to target as AVIF."""
    img = _load_image(source)
    img = img.autorot()  # auto-rotate based on EXIF orientation before anything else
    if img.get_typeof("icc-profile-data"):
        img = img.icc_transform("srgb")  # convert first: the profile is stripped on save
    if img.interpretation != "srgb":
        img = img.colourspace("srgb")
    if img.hasalpha():
        img = img.flatten(background=[255, 255, 255])  # explicit white bg, not vips' default black
    img.heifsave(
        str(target),
        Q=AVIF_QUALITY,
        compression="av1",
        bitdepth=8,
        subsample_mode="off",  # 4:4:4; the default halves colour resolution, blurring coloured lines
        keep="none",  # drop EXIF/XMP cruft that inflates file size for no visual benefit
    )


# A worker still holding more than this after an image exits. It is the base of the
# per-image estimate, so a worker kept alive fits inside its next image's reservation.
_WORKER_MAX_RSS = _ENCODE_BASE_BYTES

_thread_worker = threading.local()
_workers: list[subprocess.Popen] = []
_workers_lock = threading.Lock()


def _encode_worker(requests, replies):
    """Body of a `script.py --encode-worker` process: encodes each JSON [source, target] line
    of requests and answers with one JSON line. Memory piles up in a process that encodes
    image after image, so it exits after any image that leaves it above _WORKER_MAX_RSS."""
    for line in requests:
        source, target = json.loads(line)
        reply = {}
        try:
            _encode(Path(source), Path(target))
        except Exception as e:
            reply["error"] = str(e)[-500:]
        try:  # glibc keeps freed memory otherwise, which would make most workers exit
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass
        rss_kib = _read_stats("/proc/self/status").get("VmRSS:")
        if rss_kib is None or rss_kib * 1024 > _WORKER_MAX_RSS:
            reply["exiting"] = True
        replies.write(json.dumps(reply) + "\n")
        replies.flush()
        if "exiting" in reply:
            return


def _stop_worker():
    """Lets this thread's encoder process exit, giving its memory back."""
    worker = getattr(_thread_worker, "proc", None)
    _thread_worker.proc = None
    if worker and worker.poll() is None:
        worker.stdin.close()  # the worker exits at the end of its input
        worker.wait()


def _encode_in_child(source: Path, target: Path):
    """Runs _encode in this thread's encoder process, starting one if needed. Reusing it saves
    starting Python and libvips for every image; a killed one fails only its own image."""
    worker = getattr(_thread_worker, "proc", None)
    if worker is None or worker.poll() is not None:
        worker = _thread_worker.proc = subprocess.Popen(
            [sys.executable, __file__, "--encode-worker"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        with _workers_lock:
            _workers.append(worker)
    try:
        worker.stdin.write(json.dumps([str(source), str(target)]).encode() + b"\n")
        worker.stdin.flush()
        reply = json.loads(worker.stdout.readline() or "null")
    except (OSError, ValueError):
        reply = None
    if reply is None or reply.get("exiting"):
        _thread_worker.proc = None
        worker.kill()  # no-op if it already exited
        code = worker.wait()
        if reply is None:
            raise RuntimeError(f"encoder exited {code}")
    if "error" in reply:
        raise RuntimeError(reply["error"])


# libvips heifsave refuses any side longer than this ("image too large"), whatever the encoder.
_HEIFSAVE_MAX_SIDE = 16384


def convert_single_image(file: Path) -> tuple[int, int] | None:
    """Converts file to AVIF and replaces the original, reporting the size change.
    Animated/multi-page and oversized images are left as they are. On failure (corrupt/unreadable
    source, OS-level errors like ENAMETOOLONG), any partial output is cleaned up so it
    isn't left behind as clutter or mistaken for a real conversion; the original file is
    untouched either way."""
    new_filename = None
    try:
        if _recently_modified(file):
            return None
        old_size = file.stat().st_size

        if file.suffix.lower() == ".bmp":
            # One frame; ffprobe reads the size without the full ffmpeg decode _load_image does.
            size = _ffprobe(file, "-select_streams", "v:0", "-show_entries", "stream=width,height")
            width, height = map(int, size.split(","))
        else:
            img = _load_image(file)
            if _is_animated(file, img):
                print(f"Skipping animated/multi-page image: {file}")
                return None
            width, height = img.width, img.height  # from the header; the encoder process decodes the image
            del img  # release the file handle, or Windows refuses the unlink below
        if max(width, height) > _HEIFSAVE_MAX_SIDE:
            print(f"Skipping image over {_HEIFSAVE_MAX_SIDE} px ({width}x{height}): {file}")
            return None
        pixels = width * height
        # A waiting thread stops its idle encoder, whose memory no reservation covers.
        with _reserve(_ENCODE_BASE_BYTES + pixels * _ENCODE_BYTES_PER_PIXEL, before_waiting=_stop_worker):
            new_filename = _claim_path(file.with_suffix(".avif"))
            _encode_in_child(file, new_filename)

        shutil.copystat(file, new_filename)
        new_size = new_filename.stat().st_size
        file.unlink()  # last fallible step: the except below must not run once it's gone

        proportion = new_size / old_size * 100
        print(f"Converted: {file} -> {new_filename} ({proportion:.1f}% of original size)")
        return old_size, new_size
    except Exception as e:
        print(f"Error converting {file}: {e}")
        if new_filename:
            new_filename.unlink(missing_ok=True)
        return None


@contextmanager
def _progress(label: str, total: int):
    """Prints a progress line every PROGRESS_INTERVAL_SECONDS, and once at the end. Plain
    new lines, so it reads correctly in a log viewer. A timer thread prints it, so it keeps
    appearing during one long video. Yields tick(converted), to call once per file."""
    done = missed = 0
    start = time.monotonic()
    finished = threading.Event()

    def report():
        elapsed = time.monotonic() - start
        left = str(timedelta(seconds=round(elapsed / done * (total - done)))) if done else "?"
        filled = 20 * done // total
        print(
            f"{label} [{'#' * filled}{'-' * (20 - filled)}] {100 * done // total:3d}%  {done}/{total} | "
            f"{timedelta(seconds=round(elapsed))} elapsed, {left} left | {missed} not converted\n",
            end="", flush=True,  # one write, so worker threads can't split the line
        )

    def tick(converted: bool):
        nonlocal done, missed
        done += 1
        missed += not converted

    def run():
        while not finished.wait(PROGRESS_INTERVAL_SECONDS):
            report()

    timer = threading.Thread(target=run, daemon=True)
    if total:
        timer.start()
    try:
        yield tick
    finally:
        if total:
            finished.set()
            timer.join()
            report()


def convert_images_to_avif(files: list[Path]) -> list[tuple[int, int] | None]:
    """Converts images to AVIF and deletes the originals. Returns each file's
    (old_size, new_size) in bytes, or None where it wasn't converted."""
    global _memory_budget
    total = len(files)
    _memory_budget = _available_memory() * _MEMORY_SHARE
    limit = "no memory limit" if _memory_budget == float("inf") else f"{_human_bytes(_memory_budget)} memory budget"
    print(f"Converting {total} images to avif (up to {WORKERS} workers, {limit})...")
    results = [None] * total
    try:
        with _progress("Images", total) as tick, ThreadPoolExecutor(max_workers=WORKERS) as executor:
            future_to_index = {executor.submit(convert_single_image, f): i for i, f in enumerate(files)}
            # as_completed (not map/submission order) so progress reflects real completion
            # order - if this stalls, whatever's missing from the count is the file that's
            # stuck, not just the next one in the original list.
            for future in as_completed(future_to_index):
                results[future_to_index[future]] = future.result()
                tick(future.result() is not None)
    finally:
        # Encoder processes would otherwise sit idle, holding memory, through the video stage.
        with _workers_lock:
            workers, _workers[:] = list(_workers), []
        for worker in workers:
            worker.stdin.close()
            worker.wait()
    return results


def convert_comic(file: Path) -> list[tuple[int, int] | None]:
    """Converts the pages inside a .cbz to AVIF and replaces the archive under its own name.
    Everything else in it (order, folders, dates, other files, comment) is kept, as are pages
    that can't be converted. Returns each page's result as convert_images_to_avif does, or
    [None] if the comic was skipped or failed; the original is untouched then."""
    new_file = None
    try:
        if _recently_modified(file):
            return [None]
        print(f"Converting comic: {file}", flush=True)
        # Outside the target folder, so a killed run leaves no loose pages in it.
        with zipfile.ZipFile(file) as old, tempfile.TemporaryDirectory() as tmp:
            entries = old.infolist()
            pages = {}  # position in the archive -> extracted page
            for i, entry in enumerate(entries):
                ext = os.path.splitext(entry.filename)[1].lower()
                # "._" files are macOS metadata named after the real page.
                if ext not in IMAGE_EXTENSIONS or os.path.basename(entry.filename).startswith("._"):
                    continue
                # Named by position: names inside an archive can clash, be invalid or point elsewhere.
                pages[i] = Path(tmp) / f"{i}{ext}"
                with old.open(entry) as source, open(pages[i], "wb") as target:
                    shutil.copyfileobj(source, target)
                shutil.copystat(file, pages[i])  # a new file would be skipped as still downloading
            if not pages:
                return []

            results = convert_images_to_avif(list(pages.values()))
            converted = {i: page.with_suffix(".avif") for (i, page), r in zip(pages.items(), results) if r}
            if not converted:
                return results

            occupied = {entry.filename.lower() for entry in entries}
            # .part: if this run is killed, a later one deletes it.
            new_file = _claim_path(file.with_name(f"{file.name}.part"))
            with zipfile.ZipFile(new_file, "w") as new:
                new.comment = old.comment
                for i, entry in enumerate(entries):
                    name, data, compression = entry.filename, None, entry.compress_type
                    if i in converted:
                        name = _disambiguate(f"{os.path.splitext(name)[0]}.avif", occupied)
                        occupied.add(name.lower())
                        data, compression = converted[i].read_bytes(), zipfile.ZIP_STORED
                    info = zipfile.ZipInfo(name, entry.date_time)
                    info.compress_type = compression
                    info.create_system, info.external_attr = entry.create_system, entry.external_attr
                    new.writestr(info, old.read(entry) if data is None else data)

        # After the with: Windows can't replace an open file.
        shutil.copystat(file, new_file)
        os.replace(new_file, file)
        print(f"Converted comic: {file} ({len(converted)}/{len(pages)} pages)")
        return results
    except Exception as e:
        print(f"Error converting comic {file}: {e}")
        if new_file:
            new_file.unlink(missing_ok=True)
        return [None]


def _ffprobe(file: Path, *args: str) -> str:
    return subprocess.run(
        ["ffprobe", "-v", "error", *args, "-of", "csv=p=0", str(file)],
        stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, check=True,
    ).stdout.decode("utf-8", errors="replace").strip()


def _duration(file: Path) -> float:
    """Seconds according to the container, or 0.0 if it doesn't say."""
    try:
        return float(_ffprobe(file, "-show_entries", "format=duration"))
    except ValueError:
        return 0.0


def convert_single_video(file: Path, common_args: list[str]) -> tuple[int, int] | None:
    """Runs ffmpeg directly on one file - no thread pool, no shared conversion
    wrapper - so it's obvious exactly what command ran and what it did."""
    new_file = None
    try:
        if _recently_modified(file):
            return None
        # WebM can't carry every subtitle format, and the original gets deleted.
        if _ffprobe(file, "-select_streams", "s", "-show_entries", "stream=index"):
            print(f"Skipping video with subtitles: {file}")
            return None
        old_size = file.stat().st_size
        new_file = _claim_path(file.with_suffix(".webm"))
        cmd = [
            "ffmpeg",
            "-y",         # overwrite the empty placeholder just claimed, without prompting
            "-nostdin",   # never read from stdin - a stray overwrite/password-style prompt
                          # would otherwise block forever waiting for input that never comes
            "-i", str(file),
            *common_args,
            str(new_file),
        ]
        print(f"Running: {' '.join(cmd)}")
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        print(result.stdout.decode("utf-8", errors="replace"))

        if result.returncode != 0:
            print(f"ffmpeg exited {result.returncode} for {file}")
            new_file.unlink(missing_ok=True)
            return None

        # ffmpeg exits 0 on a cut-off input, so compare lengths before deleting it.
        # Not for GIF: it states no length, and WebM drops the hold on its last frame.
        expected = 0.0 if file.suffix.lower() == ".gif" else _duration(file)
        actual = _duration(new_file)
        if actual < expected - max(0.5, expected * 0.01):
            print(f"Output too short ({actual:.1f}s of {expected:.1f}s), keeping original: {file}")
            new_file.unlink(missing_ok=True)
            return None

        shutil.copystat(file, new_file)
        new_size = new_file.stat().st_size
        file.unlink()  # last fallible step: the except below must not run once it's gone
    except (OSError, subprocess.CalledProcessError) as e:
        print(f"Error converting {file}: {e}")
        if new_file:
            new_file.unlink(missing_ok=True)
        return None
    print(f"Converted: {file} -> {new_file} ({new_size / old_size * 100:.1f}% of original size)")
    return old_size, new_size


def convert_and_delete_to_webm(path: Path, recursive: bool = True) -> list[tuple[int, int] | None]:
    """Converts every VIDEO_EXTENSIONS file to WebM (SVT-AV1 + Opus) and deletes originals,
    one file at a time via a direct ffmpeg call.
    Returns each file's (old_size, new_size) in bytes, or None where conversion failed."""
    common_args = [
        # Every real video stream (not cover art) and every audio track; ffmpeg's default is one each.
        "-map", "0:V", "-map", "0:a?",
        "-c:v", "libsvtav1",
        "-crf", "32",
        "-preset", "4",
        # lp=0 lets SVT-AV1 pick its level of parallelism from the core count.
        # tune=0 (VQ) favors perceptual quality over PSNR, which suits flat colors and
        # sharp edges (anime line art).
        "-svtav1-params", "lp=0:tune=0",
        "-pix_fmt", "yuv420p10le",
        # Cap to 2560x1440 without upscaling smaller sources; force_divisible_by=2 also
        # guarantees even dimensions, which yuv420p10le requires (GIFs especially can
        # have odd source dimensions).
        "-vf", "scale=w='min(2560,iw)':h='min(1440,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
        "-c:a", "libopus",
        "-b:a", "96k",
        "-ac", "2"
    ]
    index = build_file_index(path, VIDEO_EXTENSIONS, recursive)
    tasks = [f for ext_files in index.values() for f in ext_files]

    total = len(tasks)
    print(f"Converting {total} videos to webm...")
    results = []
    with _progress("Videos", total) as tick:
        for i, file in enumerate(tasks, 1):
            print(f"[{i}/{total}] {file}")
            results.append(convert_single_video(file, common_args))
            tick(results[-1] is not None)
    return results


def _natural_key(name: str):
    """Sort key that compares embedded digit runs numerically (img2 before img10)."""
    return [int(chunk) if chunk.isdecimal() else chunk.lower() for chunk in re.split(r"(\d+)", name)]


def _disambiguate(base_name: str, occupied: set[str]) -> str:
    """Returns base_name, or base_name with an incrementing suffix if it's already taken.
    occupied holds lowercased names: Windows-backed folders treat A.webp and a.webp as one."""
    if base_name.lower() not in occupied:
        return base_name
    stem, suffix = base_name.rsplit(".", 1)
    n = 2
    while f"{stem}_{n}.{suffix}".lower() in occupied:
        n += 1
    return f"{stem}_{n}.{suffix}"


def _romanize(stem: str) -> str:
    """Transliterates the Japanese parts of a filename stem to romaji. Touches stems that
    contain kana, or kanji mixed with ASCII letters/digits (those would otherwise be dropped
    by sanitising; Chinese names of that shape get Japanese readings). Kanji-only stems are
    left alone. ASCII runs (IDs, page numbers) are never passed to cutlet. Returns stem
    unchanged if there's nothing to do."""
    normalized = unicodedata.normalize("NFKC", stem)  # also recomposes macOS-style dakuten
    has_kana = re.search("[\u3041-\u3096\u30a1-\u30fa]", normalized)
    mixed_kanji = re.search("[\u3005\u3400-\u4dbf\u4e00-\u9fff]", normalized) and re.search("[A-Za-z0-9]", normalized)
    if not (has_kana or mixed_kanji):
        return stem
    try:
        romaji = re.sub(r"[^\x00-\x7f]+", lambda m: f" {_katsu().romaji(m.group())} ", normalized)
    except Exception as e:
        print(f"Error transliterating {stem}: {e}")
        return stem
    return re.sub(r"[^A-Za-z0-9]+$", "", romaji.strip())


def rename_media_files(
    path: Path, extensions: set[str], log_dir: Path | None = None, recursive: bool = True
) -> int:
    """Normalises filenames for the given extensions: transliterates Japanese to romaji,
    sanitises characters and zero-pads numeric suffixes.
    Files within the same subfolder that normalise to the same name are treated as a series and disambiguated with an incrementing suffix, ordered by their
    original filenames. Each rename is recorded in RENAME_LOG in log_dir (default: path),
    relative to that folder. Returns the count of renamed files."""
    log_dir = log_dir or path

    def sanitise(filename: str, ext: str) -> str:
        name = f"{_romanize(filename[:-len(ext) - 1])}.{ext}".replace(" ", "_")
        # Pixiv multi-page downloads end in "_p{n}" (sometimes with a stray trailing
        # underscore left by earlier processing, e.g. "_p1_"); normalise that and the
        # plain "_{n}"/"img{n}" forms to a zero-padded two-digit suffix.
        name = re.sub(
            rf"(?:_|img)p?(\d{{1,2}})_*\.{ext}$",
            lambda m: f"_{int(m.group(1)):02d}.{ext}",
            name,
        )
        name = re.sub(r"[^A-Za-z0-9_.]+", "_", name)
        name = re.sub(r"_+", "_", name)
        # "1_of_34" -> "01_of_34": pad to the total's width, at least two digits.
        name = re.sub(
            rf"(?<![A-Za-z0-9])(\d+)_(of)_(\d+)_*\.{ext}$",
            lambda m: f"{int(m[1]):0{max(2, len(m[3]))}d}_{m[2]}_{int(m[3]):0{max(2, len(m[3]))}d}.{ext}",
            name,
            flags=re.IGNORECASE,
        )
        name = name.strip("_")
        # Nothing but the extension left (e.g. an all-Korean name): keep the original.
        return filename if name.startswith(".") else name

    index = build_file_index(path, extensions, recursive)

    by_folder = defaultdict(list)
    for ext_files in index.values():
        for file in ext_files:
            by_folder[file.parent].append(file)

    count = 0
    for folder, files in by_folder.items():
        base_names = {file: sanitise(file.name, file.suffix.lstrip(".")) for file in files}

        # Every name on disk, including files still waiting to be renamed: moving onto
        # one of those would overwrite it.
        occupied = {name.lower() for name in os.listdir(folder)}

        groups = defaultdict(list)
        for file in files:
            if base_names[file] != file.name:
                groups[base_names[file]].append(file)

        plan = {}
        for base_name, group in groups.items():
            for file in sorted(group, key=lambda f: _natural_key(f.name)):
                final_name = _disambiguate(base_name, occupied)
                occupied.add(final_name.lower())
                plan[file] = final_name

        for file, new_name in plan.items():
            new_path = file.with_name(new_name)
            try:
                # Opened before the move, so an unwritable log means no unrecorded rename.
                with open(log_dir / RENAME_LOG, "a", encoding="utf-8", newline="") as log:
                    shutil.move(str(file), str(new_path))
                    csv.writer(log, delimiter="\t").writerow(
                        [file.relative_to(log_dir).as_posix(), new_path.relative_to(log_dir).as_posix()]
                    )
                if new_name == base_names[file]:
                    print(f"Renamed: {file} -> {new_path}")
                else:
                    print(f"Collision resolved: {file} -> {new_path}")
                count += 1
            except OSError as e:
                print(f"Error renaming {file}: {e}")

    print(f"Renamed {count} files ({', '.join(sorted(index))}) in {path}")
    return count


def delete_part_files(path: Path, recursive: bool = True) -> int:
    """Deletes leftover .part files (unfinished downloads), skipping any still being written.
    Returns the count of deleted files."""
    count = 0
    for file in build_file_index(path, {".part"}, recursive)[".part"]:
        try:
            if _recently_modified(file):
                continue
            file.unlink()
            print(f"Deleted .part file: {file}")
            count += 1
        except Exception as e:
            print(f"Error deleting {file}: {e}")
    return count


# libvips/libheif errors that prove an AVIF's data is cut off or damaged. Any other error
# (out of memory, unsupported feature, security limit) can come from a good file.
_CORRUPT_AVIF_ERRORS = (
    "Cannot read full meta box", "Unexpected end of file", "Insufficient input data",
    "File size too small", "Corrupt frame detected",
)


def _decode_avif(data: bytes):
    """Decodes every pixel of data; raises pyvips.Error if that fails."""
    img = pyvips.Image.new_from_buffer(data, "", access="sequential", fail_on="truncated")
    with _reserve(_ENCODE_BASE_BYTES + img.width * img.height * _ENCODE_BYTES_PER_PIXEL):
        img.avg()  # opening reads only the header


def _avif_decodes(file: Path) -> bool:
    """False if file can't be read or decoded, for whatever reason."""
    try:
        _decode_avif(file.read_bytes())
        return True
    except Exception:
        return False


def delete_corrupt_avifs(path: Path) -> int:
    """Deletes every corrupt .avif under path, including ones this run didn't create.
    Returns the count of deleted files."""
    files = build_file_index(path, {".avif"})[".avif"]
    total = len(files)
    print(f"Checking {total} avif files for corruption...")
    suspects = []
    with ThreadPoolExecutor(max_workers=WORKERS) as executor:
        for i, (file, decodes) in enumerate(zip(files, executor.map(_avif_decodes, files)), 1):
            if not decodes:
                suspects.append(file)
            if i % 200 == 0 or i == total:
                print(f"  ...{i}/{total} avif files checked")
    # One at a time, see _delete_if_corrupt.
    return sum(_delete_if_corrupt(file, _decode_avif, _CORRUPT_AVIF_ERRORS) for file in suspects)


def delete_empty_folders(path: Path) -> int:
    """Deletes empty directories, deepest-first so cascading removals are caught.
    Returns the count of deleted folders."""
    count = 0
    for dirpath, _, _ in os.walk(path, topdown=False):
        item = Path(dirpath)
        if not any(item.iterdir()):
            try:
                item.rmdir()
                print(f"Deleted empty folder: {item}")
                count += 1
            except Exception as e:
                print(f"Error deleting {item}: {e}")
    return count


def _summarize_sizes(pairs: list[tuple[int, int]]) -> dict:
    """Aggregates (old_size, new_size) byte pairs into count, average % of
    original size, and total bytes before and after."""
    count = len(pairs)
    avg_proportion = (sum(new / old * 100 for old, new in pairs) / count) if count else 0.0
    return {
        "count": count,
        "avg_proportion": avg_proportion,
        "old_bytes": sum(old for old, _ in pairs),
        "new_bytes": sum(new for _, new in pairs),
    }


def _human_bytes(n: int) -> str:
    """Formats a byte count as a human-readable size, e.g. 1.4 GB."""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _human_duration(seconds: float) -> str:
    """Formats seconds as e.g. 1h 4m 5s, 2m 42s or 9s."""
    m, s = divmod(round(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s" if m else f"{s}s"


def _discord_embed(stats: dict) -> dict:
    """Builds the report embed. Zero counts are left out so what did happen stands out."""
    if stats["folders_failed"]:
        color = 0xED4245  # red: a whole folder was skipped
    elif stats["images_failed"] or stats["videos_failed"]:
        color = 0xFEE75C  # yellow: some files failed, the rest went through
    else:
        color = 0x57F287

    converted = stats["images_converted"] + stats["videos_converted"]
    saved = (stats["images_old_bytes"] + stats["videos_old_bytes"]
             - stats["images_new_bytes"] - stats["videos_new_bytes"])
    duration = _human_duration(stats["duration_seconds"])
    if converted:
        description = f"**{_human_bytes(saved)} saved** · {converted:,} files · {duration}"
    else:
        description = f"Nothing converted · {duration}"

    fields = []
    if stats["folders_failed"]:
        fields.append({
            "name": "Errors",
            "value": f"**{stats['folders_failed']:,} folders stopped by an error**",
            "inline": False,
        })
    for kind in ("images", "videos"):
        done, failed = stats[f"{kind}_converted"], stats[f"{kind}_failed"]
        if not done and not failed:
            continue
        lines = [f"{done:,} converted"]
        if failed:
            lines.append(f"**{failed:,} failed**")
        old, new = stats[f"{kind}_old_bytes"], stats[f"{kind}_new_bytes"]
        if old:
            # Totals, not an average of per-file ratios, so the numbers add up to "saved".
            lines.append(f"{(new / old - 1) * 100:+.1f}% · {_human_bytes(old)} → {_human_bytes(new)}")
        fields.append({"name": kind.capitalize(), "value": "\n".join(lines), "inline": True})
    archives = [f"{n:,} {label}" for n, label in (
        (stats["archives_extracted"], "extracted"),
        (stats["archives_skipped"], "skipped"),
    ) if n]
    if archives:
        fields.append({"name": "Archives", "value": "\n".join(archives), "inline": True})

    embed = {
        "title": "gdlc conversion report",
        "description": description,
        "color": color,
        "fields": fields,
        # Discord shows this in each reader's own timezone.
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    housekeeping = " · ".join(f"{n:,} {label}" for n, label in (
        (stats["filenames_sanitized"], "filenames sanitized"),
        (stats["files_renamed"], "renamed"),
        (stats["part_files_deleted"], ".part files deleted"),
        (stats["corrupt_avifs_deleted"], "corrupt .avif files deleted"),
        (stats["empty_folders_deleted"], "empty folders removed"),
    ) if n)
    if housekeeping:
        embed["footer"] = {"text": housekeeping}
    return embed


def send_discord_report(stats: dict, webhook_url: str):
    """POSTs a summary embed of the run's conversion metrics to a Discord webhook.
    Logs and swallows any failure - a failed notification shouldn't fail a run whose
    actual work (file conversion) already completed."""
    embed = _discord_embed(stats)

    body = json.dumps({"embeds": [embed]}).encode("utf-8")
    request = urllib.request.Request(
        webhook_url,
        data=body,
        # Discord sits behind Cloudflare, which 403s the default "Python-urllib/x.y"
        # User-Agent as bot traffic - a real UA string is required to get through.
        headers={"Content-Type": "application/json", "User-Agent": "gdlc-conversion-report/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except (urllib.error.URLError, urllib.error.HTTPError) as e:
        print(f"Error sending Discord report: {e}")


_start_time = time.time()


def stage(name: str):
    """Prints a timestamped heading."""
    print(f"\n=== [{time.time() - _start_time:7.1f}s] {name} ===", flush=True)


def process_folder(folder: Path, root: Path, totals: dict):
    """Runs every stage after extraction on one folder, adding to totals as each finishes.
    For root itself only the files directly in it are handled: its subfolders get their own
    call, and process_folders has already sanitised its names."""
    recursive = folder != root

    if recursive:
        stage("Sanitizing filenames")
        totals["filenames_sanitized"] += sanitize_filenames(folder)

    stage("Deleting .part files")
    totals["part_files_deleted"] += delete_part_files(folder, recursive)

    stage("Indexing image files")
    images = build_file_index(folder, IMAGE_EXTENSIONS, recursive)

    stage("Deleting placeholder-dimension images")
    # Dimension-based dedup only ever applied to .jpg/.png/.webp (not .jpeg) - preserved as-is.
    for ext in (".jpg", ".png", ".webp"):
        delete_image_files_of_specific_dimensions(images[ext])

    stage("Converting images to avif")
    totals["image_results"] += convert_images_to_avif([f for files in images.values() for f in files])

    stage("Converting .cbz pages to avif")
    for comic in build_file_index(folder, {".cbz"}, recursive)[".cbz"]:
        totals["image_results"] += convert_comic(comic)

    stage("Converting videos to webm")
    totals["video_results"] += convert_and_delete_to_webm(folder, recursive)

    stage("Renaming media files")
    totals["files_renamed"] += rename_media_files(folder, {".avif", ".webp", ".webm"}, root, recursive)

    if recursive:
        stage("Deleting empty folders")
        totals["empty_folders_deleted"] += delete_empty_folders(folder)


def process_folders(root: Path) -> dict:
    """Finishes each top-level folder of root (with everything nested in it) before starting
    the next, then the files directly in root. An error in one folder doesn't stop the others.
    Returns the totals over all of them."""
    totals = {
        "image_results": [], "video_results": [], "files_renamed": 0, "part_files_deleted": 0,
        "empty_folders_deleted": 0, "folders_failed": 0,
    }
    stage("Sanitizing top-level names")
    totals["filenames_sanitized"] = sanitize_filenames(root, recursive=False)

    # Symlinks are left out: os.walk doesn't follow them inside a folder, but would here.
    with os.scandir(root) as entries:
        names = sorted((e.name for e in entries if e.is_dir(follow_symlinks=False)), key=_natural_key)
    folders = [root / name for name in names] + [root]
    for i, folder in enumerate(folders, 1):
        stage(f"Folder {i}/{len(folders)}: {folder if folder != root else f'files directly in {root}'}")
        try:
            process_folder(folder, root, totals)
        except Exception as e:
            print(f"Error processing {folder}, moving on: {e}")
            totals["folders_failed"] += 1
    return totals


if __name__ == "__main__":
    if sys.argv[1:] == ["--encode-worker"]:  # see _encode_in_child
        # Replies get their own copy of stdout; anything a library prints goes to stderr instead.
        replies = os.fdopen(os.dup(1), "w")
        os.dup2(2, 1)
        _encode_worker(sys.stdin, replies)
        sys.exit()

    _katsu()  # a broken romaji install must stop the run here, not after files are converted

    stage("Unzipping archives")
    archives_extracted, archives_skipped = unzip_files(curdir)

    totals = process_folders(curdir)

    stage("Deleting corrupt .avif files")
    totals["corrupt_avifs_deleted"] = delete_corrupt_avifs(curdir)

    image_results, video_results = totals.pop("image_results"), totals.pop("video_results")

    stage("Summarizing")
    image_summary = _summarize_sizes([r for r in image_results if r is not None])
    video_summary = _summarize_sizes([r for r in video_results if r is not None])
    if video_summary["count"]:
        print(f"Average compressed_videosize_proportion: {video_summary['avg_proportion']:.1f}% of original size over {video_summary['count']} files")
    else:
        print("Average compressed_videosize_proportion: no files converted")

    if DISCORD_WEBHOOK_URL:
        stats = {
            **totals,
            "archives_extracted": archives_extracted,
            "archives_skipped": archives_skipped,
            "duration_seconds": time.time() - _start_time,
        }
        for kind, results, summary in (
            ("images", image_results, image_summary),
            ("videos", video_results, video_summary),
        ):
            stats[f"{kind}_converted"] = summary["count"]
            stats[f"{kind}_failed"] = len(results) - summary["count"]
            stats[f"{kind}_old_bytes"] = summary["old_bytes"]
            stats[f"{kind}_new_bytes"] = summary["new_bytes"]
        stage("Sending Discord report")
        send_discord_report(stats, DISCORD_WEBHOOK_URL)
    else:
        print("DISCORD_WEBHOOK_URL not set, skipping Discord report")

    stage("Done")