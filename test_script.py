"""Tests for file safety and renaming. Run: python -m unittest
pyvips, cutlet, 7zz and ffmpeg are faked, so only the file handling is tested."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock


class FakeImage:
    interpretation = "srgb"
    width = height = 100

    def __init__(self, source: Path):
        self.source = source

    def get_typeof(self, name):
        return 0

    def autorot(self):
        return self

    def hasalpha(self):
        return False

    def heifsave(self, out, **_):
        data = self.source.read_text()
        if data == "bad":
            raise RuntimeError("bad image")
        Path(out).write_text(data)


sys.modules["pyvips"] = types.SimpleNamespace(
    cache_set_max=lambda n: None,
    Error=Exception,
    Image=types.SimpleNamespace(new_from_file=lambda p, **_: FakeImage(Path(p))),
)
# Fake romaji: just enough to show which text was handed to cutlet.
ROMAJI = {"\u591c\u306e": "Yoru no", "\u3042": "A", "\u6771\u4eac": "Tokyo"}


class FakeCutlet:
    def romaji(self, text):
        return ROMAJI[text]


sys.modules["cutlet"] = types.SimpleNamespace(Cutlet=FakeCutlet)
import script

real_encode_in_child = script._encode_in_child
script._encode_in_child = script._encode  # the fake pyvips only exists in this process


class FileHandlingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        # Test files are brand new; switch off the "still being written" skip.
        patch = mock.patch.object(script, "_STABLE_AGE_SECONDS", -10**9)
        patch.start()
        self.addCleanup(patch.stop)

    def make(self, name: str, data: str | None = None) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name if data is None else data, encoding="utf-8")
        return path

    def files(self) -> dict[str, str]:
        return {
            p.relative_to(self.dir).as_posix(): p.read_text(encoding="utf-8")
            for p in self.dir.rglob("*") if p.is_file()
        }

    def test_same_stem_images_keep_every_output(self):
        self.make("a.avif")
        script.convert_images_to_avif([self.make("a.png"), self.make("a.webp")])
        files = self.files()
        self.assertEqual(files.pop("a.avif"), "a.avif")
        self.assertEqual(sorted(files), ["a_2.avif", "a_3.avif"])
        self.assertEqual(sorted(files.values()), ["a.png", "a.webp"])

    def test_memory_budget_limits_concurrent_reservations(self):
        running, peak = [], []

        def encode(cost):
            with script._reserve(cost):
                running.append(cost)
                peak.append(sum(running))
                time.sleep(0.02)
                running.remove(cost)

        with mock.patch.object(script, "_memory_budget", 10):
            threads = [threading.Thread(target=encode, args=(c,), daemon=True) for c in (4, 4, 4, 4, 25)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        self.assertEqual(len(peak), 5)  # the oversized one ran too
        self.assertTrue(all(p <= 10 or p == 25 for p in peak), peak)
        self.assertEqual(script._memory_in_use, 0)

    def test_available_memory_counts_the_zfs_cache(self):
        files = {
            "/proc/meminfo": """MemTotal:  900 kB
MemAvailable:  100 kB
""",
            "/proc/spl/kstat/zfs/arcstats": """13 1 0x01
name type data
c_min 4 1000
size 4 5000
""",
        }

        def fake_open(path):
            if path not in files:
                raise FileNotFoundError(path)
            return io.StringIO(files[path])

        with mock.patch("builtins.open", fake_open):
            self.assertEqual(script._available_memory(), 100 * 1024 + 4000)
            del files["/proc/spl/kstat/zfs/arcstats"]
            self.assertEqual(script._available_memory(), 100 * 1024)
            files.clear()
            self.assertEqual(script._available_memory(), float("inf"))

    def test_failed_image_keeps_existing_avif(self):
        self.make("a.avif")
        self.assertIsNone(script.convert_single_image(self.make("a.png", "bad")))
        self.assertEqual(self.files(), {"a.avif": "a.avif", "a.png": "bad"})

    def fake_workers(self, reply: bytes) -> list:
        """Replaces encoder processes with fakes that copy source to target and answer with
        reply (empty: die like a killed process). Returns the list of those started."""
        started = []

        class Pipe(io.BytesIO):
            def close(self):  # keep what was written readable
                pass

        class Worker:
            def __init__(self, cmd, **_):
                self.stdin, self.code = Pipe(), None
                started.append(self)

            @property
            def stdout(self):
                return self

            def readline(self):
                source, target = json.loads(self.stdin.getvalue().splitlines()[-1])
                if reply:
                    Path(target).write_bytes(Path(source).read_bytes())
                else:
                    self.code = -9
                return reply

            def poll(self):
                return self.code

            def kill(self):
                self.code = self.code or -15

            def wait(self):
                return self.code

        patch = mock.patch.object(script.subprocess, "Popen", Worker)
        patch.start()
        self.addCleanup(patch.stop)
        script._thread_worker.proc = None
        return started

    def test_killed_encoder_keeps_the_original_and_no_output(self):
        source = self.make("a.png")
        self.fake_workers(b"")
        with mock.patch.object(script, "_encode_in_child", real_encode_in_child), \
                self.assertRaisesRegex(RuntimeError, "encoder exited -9"):
            real_encode_in_child(source, self.dir / "a.avif")
        with mock.patch.object(script, "_encode_in_child", real_encode_in_child):
            self.assertIsNone(script.convert_single_image(source))
        self.assertEqual(self.files(), {"a.png": "a.png"})

    def test_encoder_process_is_reused_until_it_exits(self):
        for reply, expected in ((b"{}\n", 1), (b'{"exiting": true}\n', 2)):
            started = self.fake_workers(reply)
            with mock.patch.object(script, "_encode_in_child", real_encode_in_child):
                for name in ("a.png", "b.png"):
                    self.assertIsNotNone(script.convert_single_image(self.make(name)))
            self.assertEqual(len(started), expected)
            script._thread_worker.proc = None

    def test_encode_worker_exits_once_it_holds_too_much_memory(self):
        for name in ("a.png", "b.png"):
            self.make(name)
        requests = io.StringIO("".join(
            json.dumps([str(self.dir / n), str(self.dir / f"{n}.avif")]) + "\n" for n in ("a.png", "b.png")))
        for rss_kib, replies_expected in ((1024, ["{}", "{}"]), (10**9, ['{"exiting": true}'])):
            requests.seek(0)
            replies = io.StringIO()
            with mock.patch.object(script, "_read_stats", lambda path: {"VmRSS:": rss_kib}):
                script._encode_worker(requests, replies)
            self.assertEqual(replies.getvalue().splitlines(), replies_expected)

    def test_bmp_size_comes_from_ffprobe(self):
        costs = []

        @contextlib.contextmanager
        def reserve(cost, **_):
            costs.append(cost)
            yield

        copy = lambda source, target: target.write_bytes(source.read_bytes())
        with mock.patch.object(script, "_ffprobe", lambda *a: "40,30"), \
                mock.patch.object(script, "_reserve", reserve), \
                mock.patch.object(script, "_encode_in_child", copy):
            self.assertIsNotNone(script.convert_single_image(self.make("a.bmp")))
        self.assertEqual(costs, [script._ENCODE_BASE_BYTES + 1200 * script._ENCODE_BYTES_PER_PIXEL])

    def test_animated_png_is_left_alone(self):
        chunk = b"\x00\x00\x00\x00acTL\x00\x00\x00\x00"
        source = self.dir / "a.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk)
        self.assertIsNone(script.convert_single_image(source))
        self.assertEqual([p.name for p in self.dir.iterdir()], ["a.png"])

    def test_image_over_heifsave_limit_is_left_alone(self):
        source = self.make("a.png")
        with mock.patch.object(FakeImage, "height", script._HEIFSAVE_MAX_SIDE + 1):
            self.assertIsNone(script.convert_single_image(source))
        self.assertEqual(self.files(), {"a.png": "a.png"})

    def test_video_output_never_replaces_or_removes_existing_webm(self):
        self.make("a.webm")
        source = self.make("a.mp4")
        for code in (1, 0):
            def ffmpeg(cmd, **_):
                if cmd[0] == "ffprobe":
                    return subprocess.CompletedProcess(cmd, 0, b"")
                Path(cmd[-1]).write_text("new")
                return subprocess.CompletedProcess(cmd, code, b"")

            with mock.patch.object(script.subprocess, "run", ffmpeg):
                script.convert_single_video(source, [])
        self.assertEqual(self.files(), {"a.webm": "a.webm", "a_2.webm": "new"})

    def test_shortened_video_output_is_rejected(self):
        source = self.make("a.mkv")

        def tools(cmd, **_):
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_text("new")
                out = b""
            elif "format=duration" in cmd:
                out = b"6.0\n" if cmd[-1].endswith(".mkv") else b"2.0\n"
            else:
                out = b""
            return subprocess.CompletedProcess(cmd, 0, out)

        with mock.patch.object(script.subprocess, "run", tools):
            self.assertIsNone(script.convert_single_video(source, []))
        self.assertEqual(self.files(), {"a.mkv": "a.mkv"})

    def test_video_with_subtitles_is_left_alone(self):
        source = self.make("a.mkv")
        probe = lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, b"2\n")
        with mock.patch.object(script.subprocess, "run", probe):
            self.assertIsNone(script.convert_single_video(source, []))
        self.assertEqual(self.files(), {"a.mkv": "a.mkv"})

    def test_recently_written_files_are_not_converted(self):
        image, video = self.make("a.png"), self.make("b.mp4")
        with mock.patch.object(script, "_STABLE_AGE_SECONDS", 3600), \
                mock.patch.object(script.subprocess, "run", side_effect=AssertionError):
            self.assertIsNone(script.convert_single_image(image))
            self.assertIsNone(script.convert_single_video(video, []))
        self.assertEqual(self.files(), {"a.png": "a.png", "b.mp4": "b.mp4"})

    def test_partly_extracted_archive_is_kept(self):
        self.make("a.zip")
        self.assertEqual(self.extract(2, b"Data Error", writes=True), (0, 1))
        self.assertEqual(self.files(), {"a.zip.partial": "a.zip", "a/keep.txt": "from archive"})

    def test_rename_respects_case_insensitive_folders(self):
        self.make("a 1.webp")
        self.make("A_01.webp")
        self.make("b 1 OF 3.webp")
        script.rename_media_files(self.dir, {".webp"})
        files = self.files()
        del files[script.RENAME_LOG]
        self.assertEqual(files, {
            "A_01.webp": "A_01.webp", "a_01_2.webp": "a 1.webp", "b_01_OF_03.webp": "b 1 OF 3.webp",
        })

    def test_repaired_name_keeps_its_extension(self):
        self.make("p_.jpg")
        (self.dir / "p\udcff.jpg").write_text("x")
        script.sanitize_filenames(self.dir)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["p_.jpg", "p__2.jpg"])

    def test_progress_line_repeats_while_a_file_is_slow(self):
        out = io.StringIO()
        with mock.patch.object(script, "PROGRESS_INTERVAL_SECONDS", 0.01), contextlib.redirect_stdout(out):
            with script._progress("Videos", 2) as tick:
                tick(False)
                time.sleep(0.1)
                tick(True)
        lines = out.getvalue().splitlines()
        self.assertGreater(len(lines), 2)
        self.assertIn(" 50%  1/2 |", lines[0])
        self.assertIn("100%  2/2 |", lines[-1])
        self.assertTrue(lines[-1].endswith("1 not converted"))

    def test_progress_prints_nothing_for_no_files(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), script._progress("Images", 0):
            pass
        self.assertEqual(out.getvalue(), "")

    def extract(self, code: int, output: bytes, writes: bool):
        def sevenzip(cmd, **_):
            if writes:
                (Path(cmd[-1][2:]) / "keep.txt").write_text("from archive")
            return subprocess.CompletedProcess(cmd, code, output)

        with mock.patch.object(script.subprocess, "run", sevenzip):
            return script.unzip_files(self.dir)

    def test_unreadable_archive_leaves_existing_folder_and_itself(self):
        for code, output in ((2, b"Wrong password"), (2, b"Data Error")):
            self.make("a.zip")
            self.make("a/keep.txt", "mine")
            self.assertEqual(self.extract(code, output, writes=False), (0, 1))
            self.assertEqual(self.files(), {"a.zip": "a.zip", "a/keep.txt": "mine"})

    def test_extraction_does_not_overwrite_existing_folder(self):
        self.make("a.zip")
        self.make("a/keep.txt", "mine")
        self.assertEqual(self.extract(0, b"", writes=True), (1, 0))
        self.assertEqual(self.files(), {"a/keep.txt": "mine", "a_2/keep.txt": "from archive"})

    def test_rename_never_overwrites(self):
        self.make("a(1).webp")
        self.make("a_1_.webp")
        script.rename_media_files(self.dir, {".webp"})
        files = self.files()
        del files[script.RENAME_LOG]
        self.assertEqual(sorted(files.values()), ["a(1).webp", "a_1_.webp"])

    def test_non_latin_name_without_kana_is_kept(self):
        names = ("한.webp", "東京.webp")  # Korean, kanji only
        for name in names:
            self.make(name)
        script.rename_media_files(self.dir, {".webp"})
        self.assertEqual(self.files(), {n: n for n in names})

    def test_n_of_m_page_numbers_are_padded(self):
        cases = {
            "a 1 of 34.webp": "a_01_of_34.webp",
            "b (2 of 5).webp": "b_02_of_05.webp",
            "c 7 of 120.webp": "c_007_of_120.webp",
            "d_10_of_34.webp": "d_10_of_34.webp",
            "3 of 9.webp": "03_of_09.webp",
        }
        for name in cases:
            self.make(name)
        script.rename_media_files(self.dir, {".webp"})
        files = self.files()
        files.pop(script.RENAME_LOG)
        self.assertEqual(files, {new: old for old, new in cases.items()})

    def test_kanji_mixed_with_ascii_is_romanized(self):
        self.make("東京_01.webp", "x")
        script.rename_media_files(self.dir, {".webp"})
        files = self.files()
        del files[script.RENAME_LOG]
        self.assertEqual(files, {"Tokyo_01.webp": "x"})

    def test_japanese_name_is_romanized_and_logged(self):
        self.make("sub/夜の_p1.webp", "x")
        self.make("sub/あ.webp", "y")
        self.make("sub/A.webp", "taken")
        script.rename_media_files(self.dir, {".webp"})
        files = self.files()
        log = files.pop(script.RENAME_LOG).splitlines()
        self.assertEqual(
            files, {"sub/Yoru_no_01.webp": "x", "sub/A_2.webp": "y", "sub/A.webp": "taken"}
        )
        self.assertEqual(
            sorted(log),
            sorted(["sub/夜の_p1.webp\tsub/Yoru_no_01.webp", "sub/あ.webp\tsub/A_2.webp"]),
        )

    def test_each_top_level_folder_is_finished_before_the_next(self):
        for name in ("B/b 1.png", "A/Set1/a 1.png", "A/Set2/a 2.png", "loose 1.png",
                     "A/dl/x.part", "loose.PART", "B/keep.partial"):
            self.make(name)
        (self.dir / "A/empty/deeper").mkdir(parents=True)
        (self.dir / "C").mkdir()
        (self.dir / "D\udcff").mkdir()
        self.make("D\udcff/d 1.png", "d")
        calls = []
        real_images, real_rename = script.convert_images_to_avif, script.rename_media_files

        def images(files):
            calls.append(("convert", sorted(f.relative_to(self.dir).as_posix() for f in files)))
            return real_images(files)

        def rename(path, *args):
            calls.append(("rename", path.relative_to(self.dir).as_posix()))
            return real_rename(path, *args)

        with mock.patch.object(script, "convert_images_to_avif", images), \
                mock.patch.object(script, "rename_media_files", rename):
            totals = script.process_folders(self.dir)

        self.assertEqual(calls, [
            ("convert", ["A/Set1/a 1.png", "A/Set2/a 2.png"]), ("rename", "A"),
            ("convert", ["B/b 1.png"]), ("rename", "B"),
            ("convert", []), ("rename", "C"),
            ("convert", ["D_/d 1.png"]), ("rename", "D_"),
            ("convert", ["loose 1.png"]), ("rename", "."),
        ])
        files = self.files()
        log = files.pop(script.RENAME_LOG).splitlines()  # one log, in the root
        self.assertEqual(
            sorted(files),
            ["A/Set1/a_01.avif", "A/Set2/a_02.avif", "B/b_01.avif", "B/keep.partial", "D_/d_01.avif", "loose_01.avif"],
        )
        self.assertIn("A/Set1/a 1.avif\tA/Set1/a_01.avif", log)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir() if p.is_dir()), ["A", "B", "D_"])
        self.assertEqual(len(totals["image_results"]), 5)
        self.assertEqual(
            {k: v for k, v in totals.items() if isinstance(v, int)},
            {"filenames_sanitized": 1, "files_renamed": 5, "part_files_deleted": 2,
             "empty_folders_deleted": 4, "folders_failed": 0},
        )

    def make_comic(self, name: str, entries: dict[str, str]) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.comment = b"tags"
            for entry, data in entries.items():
                z.writestr(entry, data)
        return path

    def test_comic_pages_are_converted_in_place(self):
        comic = self.make_comic("a.cbz", {
            "ch1/": "", "ch1/p2.png": "two", "ch1/P2.jpg": "two again", "ch1/p1.JPG": "one",
            "ch1/p3.png": "bad", "p4.avif": "four", "__MACOSX/._p1.jpg": "junk", "ComicInfo.xml": "<info/>",
        })
        results = script.convert_comic(comic)
        self.assertEqual([r is not None for r in results], [True, True, True, False])
        self.assertEqual([p.name for p in self.dir.iterdir()], ["a.cbz"])
        with zipfile.ZipFile(comic) as z:
            self.assertEqual([(n, z.read(n).decode()) for n in z.namelist()], [
                ("ch1/", ""), ("ch1/p2.avif", "two"), ("ch1/P2_2.avif", "two again"), ("ch1/p1.avif", "one"),
                ("ch1/p3.png", "bad"), ("p4.avif", "four"), ("__MACOSX/._p1.jpg", "junk"), ("ComicInfo.xml", "<info/>"),
            ])
            self.assertEqual(z.comment, b"tags")
            self.assertEqual(z.getinfo("ch1/p1.avif").compress_type, zipfile.ZIP_STORED)
            self.assertEqual(z.getinfo("ComicInfo.xml").compress_type, zipfile.ZIP_DEFLATED)

        before = comic.read_bytes()  # only the bad page is left: nothing to gain from a rewrite
        self.assertEqual(script.convert_comic(comic), [None])
        self.assertEqual(comic.read_bytes(), before)

    def test_comic_that_cannot_be_converted_is_left_alone(self):
        self.make("fake.cbz", "Rar!")
        cut = self.make_comic("damaged.cbz", {"p1.png": "page one " * 20})
        data = bytearray(cut.read_bytes())
        data[40] ^= 0xFF  # inside the page's compressed data
        cut.write_bytes(data)
        self.make_comic("text.cbz", {"readme.txt": "no pages"})
        before = {p.name: p.read_bytes() for p in self.dir.iterdir()}
        self.assertEqual(script.convert_comic(self.dir / "fake.cbz"), [None])
        self.assertEqual(script.convert_comic(cut), [None])
        self.assertEqual(script.convert_comic(self.dir / "text.cbz"), [])
        self.assertEqual({p.name: p.read_bytes() for p in self.dir.iterdir()}, before)

    def test_failed_comic_write_keeps_the_original(self):
        comic = self.make_comic("a.cbz", {"p1.png": "one"})
        self.make("a.cbz.part", "mine")
        before = comic.read_bytes()
        for target, name in ((script.zipfile.ZipFile, "writestr"), (script.os, "replace")):
            with mock.patch.object(target, name, side_effect=OSError("disk full")):
                self.assertEqual(script.convert_comic(comic), [None])
            self.assertEqual(comic.read_bytes(), before)
            self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["a.cbz", "a.cbz.part"])
            self.assertEqual((self.dir / "a.cbz.part").read_text(), "mine")

    def test_comic_keeps_its_modified_time_and_respects_the_age_check(self):
        comic = self.make_comic("a.cbz", {"p1.png": "one"})
        with mock.patch.object(script, "_STABLE_AGE_SECONDS", 60):
            self.assertEqual(script.convert_comic(comic), [None])  # just written
            hour_ago = time.time() - 3600
            os.utime(comic, (hour_ago, hour_ago))
            self.assertIsNotNone(script.convert_comic(comic)[0])  # its pages must count as old too
        self.assertAlmostEqual(comic.stat().st_mtime, hour_ago, delta=2)

    def test_comics_are_converted_in_every_folder(self):
        self.make_comic("A/sub/My Comic 1.CBZ", {"p1.png": "one"})
        self.make_comic("loose.cbz", {"p1.png": "one", "p2.png": "two"})
        totals = script.process_folders(self.dir)
        self.assertEqual(len([r for r in totals["image_results"] if r]), 3)
        for name in ("A/sub/My Comic 1.CBZ", "loose.cbz"):
            with zipfile.ZipFile(self.dir / name) as z:
                self.assertIn("p1.avif", z.namelist())

    def test_only_provably_corrupt_avifs_are_deleted(self):
        errors = {
            "cut off": "heif: Invalid input: Unexpected end of file (2.100)",
            "damaged": "heif: Invalid input: Unspecified: Corrupt frame detected (2.0)",
            "not an image": "VipsForeignLoad: buffer is not in a known format",
            "\0\0\0\x1cftypavis": "VipsForeignLoad: buffer is not in a known format",
            "no memory": "heif: Memory allocation error: Security limit exceeded (6.1000)",
        }

        def load(data, *_, **__):
            def avg():
                if data.decode() in errors:
                    raise script.pyvips.Error(errors[data.decode()])
            return types.SimpleNamespace(width=1, height=1, avg=avg)

        for name, data in (("good.avif", "good"), ("sub/cut.AVIF", "cut off"), ("damaged.avif", "damaged"),
                           ("text.avif", "not an image"), ("animated.avif", "\0\0\0\x1cftypavis"),
                           ("memory.avif", "no memory"), ("other.png", "damaged")):
            self.make(name, data)
        locked = self.make("locked.avif", "damaged")
        real_read = Path.read_bytes

        def read(path):
            if path == locked:
                raise PermissionError("locked")
            return real_read(path)

        with mock.patch.object(script.pyvips.Image, "new_from_buffer", load, create=True), \
                mock.patch.object(Path, "read_bytes", read):
            with mock.patch.object(script, "_STABLE_AGE_SECONDS", 60):
                self.assertEqual(script.delete_corrupt_avifs(self.dir), 0)  # may still be downloading
            self.assertEqual(script.delete_corrupt_avifs(self.dir), 3)
        self.assertEqual(
            sorted(self.files()), ["animated.avif", "good.avif", "locked.avif", "memory.avif", "other.png"])

    def test_unopenable_images_are_deleted_only_if_format_is_unknown(self):
        def fail(text):
            raise script.pyvips.Error(text)

        def load(data, *_):
            if data != b"fine":
                fail("buffer is not in a known format" if data != b"no memory" else "out of memory")

        corrupt, locked, memory, heif, bmp, fine = files = [
            self.make("corrupt.jpg", "junk"), self.make("locked.jpg", "junk"), self.make("memory.png", "no memory"),
            self.make("heif.jpg", "\0\0\0\x1cftypavis"), self.make("bmp.jpg", "BM pixels"),
            self.make("fine.webp", "fine"),
        ]
        real_read = Path.read_bytes

        def read(path):
            if path == locked:
                raise PermissionError("locked")
            return real_read(path)

        # The threaded pass blames every file, as a locked or mixed-up one would be.
        with mock.patch.object(script.pyvips.Image, "new_from_file",
                               lambda p, **_: fail(f"{p} is not a known file format")), \
                mock.patch.object(script.pyvips.Image, "new_from_buffer", load, create=True), \
                mock.patch.object(Path, "read_bytes", read):
            self.assertEqual(script.delete_image_files_of_specific_dimensions(files), 1)
        self.assertFalse(corrupt.exists())
        self.assertEqual(sorted(files), sorted([locked, memory, heif, bmp, fine]))  # still go on to conversion
        self.assertTrue(all(f.exists() for f in files))

    def test_error_in_one_folder_does_not_stop_the_others(self):
        self.make("A/a.png")
        self.make("B/b.png")
        real = script.convert_and_delete_to_webm

        def videos(path, *args):
            if path.name == "A":
                raise OSError("disk trouble")
            return real(path, *args)

        with mock.patch.object(script, "convert_and_delete_to_webm", videos):
            totals = script.process_folders(self.dir)
        self.assertEqual(sorted(self.files()), ["A/a.avif", "B/b.avif"])
        self.assertEqual(totals["folders_failed"], 1)
        self.assertEqual(len(totals["image_results"]), 2)  # work done before the error still counts


class DiscordEmbedTests(unittest.TestCase):
    STATS = {
        "images_converted": 4, "images_failed": 0, "images_old_bytes": 4000, "images_new_bytes": 1000,
        "videos_converted": 0, "videos_failed": 0, "videos_old_bytes": 0, "videos_new_bytes": 0,
        "archives_extracted": 0, "archives_skipped": 0, "filenames_sanitized": 0, "files_renamed": 4,
        "part_files_deleted": 0, "empty_folders_deleted": 0, "corrupt_avifs_deleted": 0, "folders_failed": 0,
        "duration_seconds": 162.4,
    }

    def test_clean_run_hides_zero_counts(self):
        embed = script._discord_embed(self.STATS)
        self.assertEqual(embed["color"], 0x57F287)
        self.assertEqual(embed["description"], "**2.9 KB saved** · 4 files · 2m 42s")
        self.assertEqual(embed["fields"], [
            {"name": "Images", "value": "4 converted\n-75.0% · 3.9 KB → 1000.0 B", "inline": True},
        ])
        self.assertEqual(embed["footer"], {"text": "4 renamed"})

    def test_failures_set_colour_and_show(self):
        embed = script._discord_embed({**self.STATS, "videos_failed": 1})
        self.assertEqual(embed["color"], 0xFEE75C)
        self.assertEqual(embed["fields"][1], {"name": "Videos", "value": "0 converted\n**1 failed**", "inline": True})
        embed = script._discord_embed({**self.STATS, "folders_failed": 2})
        self.assertEqual(embed["color"], 0xED4245)
        self.assertEqual(embed["fields"][0]["name"], "Errors")

    def test_durations(self):
        self.assertEqual([script._human_duration(s) for s in (9, 162.4, 3845)], ["9s", "2m 42s", "1h 4m 5s"])


if __name__ == "__main__":
    unittest.main()
