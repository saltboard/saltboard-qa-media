# SPDX-FileCopyrightText: 2026 Bartłomiej Krukowski and the Saltboard contributors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests of check_evidence.py. Every fixture is synthetic and generated here: tiny WebP images and PNGs, file
names and folder names following the formats, and a fake REST API (plus one local HTTP server for the client)."""

from __future__ import annotations

import datetime
import hashlib
import http.server
import json
import pathlib
import struct
import subprocess
import tempfile
import threading
import unittest
import zipfile
import zlib
from typing import ClassVar
from unittest import mock

import check_evidence as ce

SOURCE = "example/app"
MEDIA = "example/app-media"
TODAY = datetime.date(2026, 12, 20)
SHA = "5b7a7c0" + "1" * 33
RUN_ID = "49100000001"
ROOT = ce.EVIDENCE_ROOT
TOP = "000182-pr"
SUB = f"2026-12-13_{RUN_ID}_5b7a7c0_today-en-ar"
IMAGE_NAMES = [
    "today_typical-day_loaded_ar_fs200_360x800_dark.webp",
    "today_typical-day_loaded_en_fs100_360x800_light.webp",
]


def chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def png(
    width: int = 2,
    height: int = 2,
    colour: int = 2,
    depth: int = 8,
    interlace: int = 0,
    seed: int = 0,
    before_idat: tuple[bytes, ...] = (),
    raw: bytes | None = None,
) -> bytes:
    """A valid PNG with filter type 0 rows (or the given decompressed data) and optional extra chunks."""
    if raw is None:
        bits = ce.CHANNELS[colour] * depth
        passes = []
        if interlace:
            for x0, y0, dx, dy in ce.ADAM7:
                w = (width - x0 + dx - 1) // dx if width > x0 else 0
                h = (height - y0 + dy - 1) // dy if height > y0 else 0
                if w and h:
                    passes.append((w, h))
        else:
            passes.append((width, height))
        raw = b"".join(
            (b"\0" + bytes((seed + y + x) % 256 for x in range((w * bits + 7) // 8))) for w, h in passes
            for y in range(h)
        )
    header = struct.pack(">IIBBBBB", width, height, depth, colour, 0, 0, interlace)
    extra = list(before_idat)
    if colour == 3 and not any(c[4:8] == b"PLTE" for c in extra):
        extra.append(chunk(b"PLTE", bytes(range(6))))
    return (ce.PNG_SIGNATURE + chunk(b"IHDR", header) + b"".join(extra) + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


# The bitstream of a real lossless image of 3x2 px, without its header.
WEBP_PIXELS = bytes.fromhex("0f7001bf8d2093b6693bff8af7cc7fb01f5e7010d1ff08")


def webp(width: int = 3, height: int = 2, seed: int = 0, version: int = 0, kind: bytes = b"VP8L",
         signature: bytes = b"\x2f", body: bytes | None = None, after: bytes = b"") -> bytes:
    """A WebP of one chunk. A `seed` other than 0 makes the content differ; the validator does not decode it."""
    if body is None:
        body = signature + struct.pack("<I", width - 1 | height - 1 << 14 | version << 29) + WEBP_PIXELS
        body += bytes([seed]) if seed else b""
    chunks = kind + struct.pack("<I", len(body)) + body + b"\0" * (len(body) % 2) + after
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WEBP" + chunks


def readme(hashes: dict[str, str], kind: str = "pull", number: int = 182, sha: str = SHA, run_id: str = RUN_ID,
           extra: str = "") -> bytes:
    rows = "\n".join(f"| `{name}` | `{digest}` |" for name, digest in hashes.items())
    return (
        f"# Evidence\n\nFor https://github.com/{SOURCE}/{kind}/{number}, rendered from "
        f"https://github.com/{SOURCE}/commit/{sha}.\n\nRun: https://github.com/{MEDIA}/actions/runs/{run_id}\n\n"
        f"| File | SHA-256 |\n|---|---|\n{rows}\n{extra}"
    ).encode()


def added(path: str, data: bytes, regular: bool = True, size: int | None = None) -> ce.AddedFile:
    return ce.AddedFile(path, len(data) if size is None else size, regular, lambda: data)


def evidence(names=None, top=TOP, sub=SUB, seed=0, readme_bytes=None, **readme_args) -> list[ce.AddedFile]:
    """A complete subfolder: the images and a README.md that lists them."""
    names = IMAGE_NAMES if names is None else names
    images = {name: webp(seed=seed + i) for i, name in enumerate(names)}
    table = {name: hashlib.sha256(data).hexdigest() for name, data in images.items()}
    files = [added(f"{ROOT}/{top}/{sub}/{name}", data) for name, data in images.items()]
    files.append(added(f"{ROOT}/{top}/{sub}/README.md", readme_bytes or readme(table, **readme_args)))
    return files


class FakeGitHub:
    def __init__(self, kinds=None, size_kib=1024, pulls=None):
        self.kinds = {182: "pr", 183: "issue"} if kinds is None else kinds
        self.size_kib = size_kib
        self.pulls = pulls or {}

    def item_kind(self, repository, number):
        assert repository == SOURCE
        kind = self.kinds.get(number)
        if isinstance(kind, Exception):
            raise kind
        return kind

    def repository_size_kib(self, repository):
        assert repository == MEDIA
        return self.size_kib

    def pull(self, repository, number):
        assert repository == MEDIA
        if number not in self.pulls:
            raise ce.CheckError(f"GET repos/{repository}/pulls/{number} answered HTTP 404")
        return self.pulls[number]


def run(files, base=frozenset(), github=None, **kwargs) -> ce.Report:
    return ce.check_evidence(files, set(base), github or FakeGitHub(), SOURCE, MEDIA, today=TODAY, **kwargs)


def errors(report: ce.Report) -> str:
    return "\n".join(report.errors)


class PngTest(unittest.TestCase):
    def test_valid_images(self):
        for image in (
            png(),
            png(colour=6),
            png(colour=0, depth=1, width=9, height=3),
            png(colour=0, depth=16),
            png(colour=4),
            png(colour=3, depth=4, width=5),
            png(width=9, height=11, interlace=1),
            png(width=1, height=1, interlace=1),
            png(before_idat=(chunk(b"sRGB", b"\0"), chunk(b"sBIT", b"\x08\x08\x08"), chunk(b"pHYs", bytes(9)))),
        ):
            self.assertEqual(ce.check_png(image), [])

    def test_metadata_chunks_are_refused(self):
        for kind in (b"tEXt", b"iTXt", b"zTXt", b"eXIf", b"tIME", b"gAMA", b"iCCP"):
            problems = ce.check_png(png(before_idat=(chunk(kind, b"x"),)))
            self.assertEqual(len(problems), 1, kind)
            self.assertIn(f"metadata chunk {kind.decode()}", problems[0])

    def test_other_chunks_are_refused(self):
        self.assertIn("prVt is not allowed", ce.check_png(png(before_idat=(chunk(b"prVt", b"secret"),)))[0])

    def test_broken_structure(self):
        good = png()
        cases = {
            "no PNG signature": b"GIF89a" + good[6:],
            "wrong CRC in IHDR": good[:29] + bytes([good[29] ^ 1]) + good[30:],
            "the first chunk is not IHDR": ce.PNG_SIGNATURE + chunk(b"sRGB", b"\0") + good[8:],
            "ends inside a chunk": good[:-6],
            "data after IEND": good + b"x",
            "not four ASCII letters": good[:-12] + chunk(b"IE1D", b""),
            "no IDAT": good[:33] + chunk(b"IEND", b""),
            "IEND is not empty": good[:-12] + chunk(b"IEND", b"x"),
            "more than one IHDR": good[:33] + good[8:33] + good[33:],
            "IDAT chunks are not consecutive": good[:-12] + chunk(b"sRGB", b"\0") + chunk(b"IDAT", b"")
            + chunk(b"IEND", b""),
            "runs past the end": good[:8] + struct.pack(">I", 10**6) + good[12:],
        }
        for expected, data in cases.items():
            problems = ce.check_png(data)
            self.assertEqual(len(problems), 1, expected)
            self.assertIn(expected, problems[0])

    def test_header_values(self):
        self.assertIn("invalid colour type", ce.check_png(png(colour=2, depth=4))[0])
        self.assertIn("invalid colour type", ce.check_png(png(colour=5, depth=8, raw=b"\0"))[0])
        self.assertIn("without PLTE", ce.check_png(png(colour=3).replace(chunk(b"PLTE", bytes(range(6))), b""))[0])
        self.assertIn("PLTE in a greyscale", ce.check_png(png(colour=0, before_idat=(chunk(b"PLTE", bytes(3)),)))[0])
        self.assertIn("zero", ce.check_png(png(width=0, raw=b"\0\0"))[0])
        self.assertIn("too large", ce.check_png(png(width=100000, height=100000, raw=b"\0"))[0])

    def test_pixel_data(self):
        self.assertIn("does not match the size", ce.check_png(png(raw=b"\0" * 6))[0])
        self.assertIn("does not match the size", ce.check_png(png(raw=b"\0" * 15))[0])
        self.assertIn("unknown row filter type", ce.check_png(png(raw=b"\x05" + b"\0" * 13))[0])
        broken = png()
        start = broken.index(b"IDAT") + 4
        length = struct.unpack(">I", broken[start - 8:start - 4])[0]
        body = b"\xff" * length
        broken = broken[:start - 8] + chunk(b"IDAT", body) + broken[start + length + 4:]
        self.assertIn("does not decompress", ce.check_png(broken)[0])

    def test_zlib_stream(self):
        raw = b"\0" + bytes(6) + b"\0" + bytes(6)

        def with_idat(body: bytes) -> bytes:
            good = png()
            start = good.index(b"IDAT") - 4
            return good[:start] + chunk(b"IDAT", body) + chunk(b"IEND", b"")

        self.assertEqual(ce.check_png(with_idat(zlib.compress(raw))), [])
        # Data after the end of the zlib stream.
        self.assertIn("does not match the size", ce.check_png(with_idat(zlib.compress(raw) + b"\0\0"))[0])
        # A stream that holds the pixels but never ends.
        compressor = zlib.compressobj()
        unfinished = compressor.compress(raw) + compressor.flush(zlib.Z_SYNC_FLUSH)
        self.assertIn("does not match the size", ce.check_png(with_idat(unfinished))[0])

    def test_ihdr_length(self):
        good = png()
        header = good[16:29]
        self.assertIn("IHDR has the wrong length",
                      ce.check_png(ce.PNG_SIGNATURE + chunk(b"IHDR", header + b"\0") + good[33:])[0])

    def test_decompression_is_bounded(self):
        # 1x1 px that inflates to 50 MB: refused after expected + 1 bytes, which are all that is inflated.
        sizes = []
        real = zlib.decompressobj

        class Spy:
            def __init__(self):
                self.inner = real()

            def decompress(self, data, max_length=0):
                out = self.inner.decompress(data, max_length)
                sizes.append(len(out))
                return out

            def __getattr__(self, name):
                return getattr(self.inner, name)

        with mock.patch.object(ce.zlib, "decompressobj", Spy):
            problems = ce.check_png(png(width=1, height=1, raw=bytes(50_000_000)))
        self.assertIn("does not match the size", problems[0])
        self.assertEqual(sizes, [5])


class WebpTest(unittest.TestCase):
    def test_valid_images(self):
        # What the render's encoder (libwebp) writes for the image of WEBP_PIXELS.
        encoded = bytes.fromhex("5249464628000000574542505650384c1c0000002f024000000f7001bf8d2093b6693bff8af7cc7fb01f5e7010"
                                "d1ff08")
        self.assertEqual(webp(), encoded)
        for image in (encoded, webp(seed=1), webp(width=1080, height=2400), webp(width=ce.MAX_SIDE_PX, height=1)):
            self.assertEqual(ce.check_webp(image), [])

    def test_broken_or_other_containers(self):
        good = webp()
        extended = b"VP8X" + struct.pack("<I", 10) + bytes(10)
        for message, data in {
            "no WebP signature": png(),
            "the size in the RIFF header": good + b"\0",
            "the size in the RIFF header is not": good[:-2],
            "not VP8L": webp(kind=b"VP8 "),  # lossy
            '"VP8X", not VP8L': b"RIFF" + struct.pack("<I", len(good) + 10) + b"WEBP" + extended + good[12:],
            "data after the VP8L chunk": webp(after=b"EXIF" + struct.pack("<I", 2) + b"me"),
            "no lossless image data": webp(signature=b"\x2e"),
            "no lossless image data ": webp(body=b"\x2f\0\0\0\0"),
            "unknown version 1": webp(version=1),
            "too large": webp(width=ce.MAX_SIDE_PX + 1),
            "is too large": webp(width=ce.MAX_SIDE_PX, height=ce.MAX_SIDE_PX),
            "the padding is not zero": webp(seed=1)[:-1] + b"\1",
            "runs past the end": good[:16] + struct.pack("<I", 1000) + good[20:],
            "ends inside a chunk": b"RIFF" + struct.pack("<I", 8) + b"WEBPVP8L",
        }.items():
            with self.subTest(message):
                problems = ce.check_webp(data)
                self.assertEqual(len(problems), 1)
                self.assertIn(message.strip(), problems[0])
        for size in range(12):
            self.assertEqual(ce.check_webp(good[:size]), ["no WebP signature"])


class NameTest(unittest.TestCase):
    def test_image_names(self):
        for name in (
            "today_typical-day_loaded_ar_fs200_360x800_dark.webp",
            "metric-vo2-max_vo2max-older-than-60-days_429_ar_fs200_360x800_dark.webp",
            "week_typical-day_cold-start_zh-Hans_fs85_411x914_light.webp",
            "settings_empty-account_failed_pt-BR_fs115_2400x2400_light.webp",
            "login_typical-day_offline_en-XA_fs100_240x240_dark.webp",
            "week_typical-day_loaded_en_fs100_411x914_light_at-body-battery.webp",
            "settings_typical-day_loaded_en_fs100_411x914_dark_at-end.webp",
            "settings_typical-day_loaded_en_fs100_411x914_dark_at-1800dp.webp",
            "set2_week_typical-day_loaded_en_fs100_411x914_light_at-weight.webp",
        ):
            self.assertTrue(ce.IMAGE.fullmatch(name), name)
        self.assertEqual(ce.IMAGE.fullmatch("week_typical-day_loaded_en_fs100_411x914_light_at-weight.webp")["scroll"],
                         "weight")
        self.assertIsNone(ce.IMAGE.fullmatch("week_typical-day_loaded_en_fs100_411x914_light.webp")["scroll"])
        match = ce.IMAGE.fullmatch("set9_week_typical-day_loaded_en_fs100_411x914_light.webp")
        self.assertEqual((match["set"], match["screen"], match["language"]), ("9", "week", "en"))
        self.assertIsNone(ce.IMAGE.fullmatch("week_typical-day_loaded_en_fs100_411x914_light.webp")["set"])
        for name in (
            "today_typical-day_loaded_ar_fs200_360x800_dark.PNG",
            "today_typical-day_loaded_ar_fs200_360x800_dim.webp",
            "today_typical-day_loaded_ar_200_360x800_dark.webp",
            "Today_typical-day_loaded_ar_fs200_360x800_dark.webp",
            "today_typical_day_loaded_ar_fs200_360x800_dark.webp",
            "today_typical-day_loaded_ar_fs200_360x800_dark.webp.webp",
            "today_typical-day_loaded_ar_fs200_360x800_dark.jpg",
            "today_typical-day_loaded_ar_fs200_360X800_dark.webp",
            "today_typical-day_loaded_ar_fs２00_360x800_dark.webp",
            "week_typical-day_loaded_en_fs100_411x914_light_at-.webp",
            "week_typical-day_loaded_en_fs100_411x914_light_at-Weight.webp",
            "week_typical-day_loaded_en_fs100_411x914_light_weight.webp",
            "week_typical-day_loaded_en_fs100_411x914_light_at-body_battery.webp",
            "set0_week_typical-day_loaded_en_fs100_411x914_light.webp",
            "set10_week_typical-day_loaded_en_fs100_411x914_light.webp",
            "set1_set2_week_typical-day_loaded_en_fs100_411x914_light.webp",
        ):
            self.assertFalse(ce.IMAGE.fullmatch(name), name)
        base = "today_typical-day_loaded_en_fs100_411x914_light_at-"
        longest = base + "a" * (ce.MAX_IMAGE_NAME_LENGTH - len(base) - len(".webp")) + ".webp"
        self.assertTrue(ce.IMAGE.fullmatch(longest))
        self.assertFalse(ce.IMAGE.fullmatch(longest.replace(".webp", "a.webp")))

    def test_folder_names(self):
        for name in ("000182-pr", "000183-issue", "999999-pr"):
            self.assertTrue(ce.NUMBER_FOLDER.fullmatch(name), name)
        for name in ("182-pr", "000182-PR", "000182-pull", "0000182-pr", "000182-pr-today", "000182_pr"):
            self.assertFalse(ce.NUMBER_FOLDER.fullmatch(name), name)
        for name in (SUB, "2026-12-20_49200000003_a1b2c3d_rings-200", "2026-12-13_1_0000000_x"):
            self.assertTrue(ce.SUBFOLDER.fullmatch(name), name)
        for name in (
            "2026-12-13_49100000001_5b7a7c0",
            "2026-12-13_49100000001_5b7a7c0_",
            "2026-12-13_49100000001_5B7A7C0_today",
            "2026-12-13_49100000001_5b7a7c01_today",
            "2026-12-13_049100000001_5b7a7c0_today",
            "26-12-13_49100000001_5b7a7c0_today",
            "2026-12-13_49100000001_5b7a7c0_Today-EN",
            "2026-12-13_49100000001_5b7a7c0_today--en",
            "2026-12-13_49100000001_5b7a7c0_today_en",
            "2026-12-13_49100000001_5b7a7c0_today-en-",
        ):
            self.assertFalse(ce.SUBFOLDER.fullmatch(name), name)


class ReadmeTest(unittest.TestCase):
    sub = ce.Subfolder(TOP, SUB, 182, "pr", RUN_ID, "5b7a7c0")
    table: ClassVar[dict[str, str]] = {IMAGE_NAMES[0]: "a" * 64}

    def problems(self, data: bytes) -> str:
        return "\n".join(ce.check_readme(data, self.sub, SOURCE, MEDIA)[1])

    def test_valid(self):
        hashes, problems = ce.check_readme(readme(self.table), self.sub, SOURCE, MEDIA)
        self.assertEqual(problems, [])
        self.assertEqual(hashes, self.table)

    def test_links(self):
        self.assertIn("does not link https://github.com/example/app/pull/182",
                      self.problems(readme(self.table, kind="issues")))
        self.assertIn("does not link https://github.com/example/app/pull/182",
                      self.problems(readme(self.table, number=1823)))
        self.assertIn("exactly one commit", self.problems(readme(self.table, sha="a" * 40)))
        second = f"https://github.com/{SOURCE}/commit/{'b' * 40}"
        self.assertIn("exactly one commit", self.problems(readme(self.table, extra=second)))
        self.assertIn("does not link the run", self.problems(readme(self.table, run_id="49100000002")))
        for outside in ("![x](https://tracker.example/p.webp)", "https://github.com/example/app-other/x",
                        "![x](HTTPS://tracker.example/p.webp)", "<img src=//tracker.example/p.webp>",
                        "see www.tracker.example", "ftp://tracker.example/x",
                        "HTTPS://GITHUB.COM/example/app/pull/182"):
            self.assertIn("links outside", self.problems(readme(self.table, extra=outside)))

    def test_text(self):
        self.assertIn("not UTF-8", self.problems(readme(self.table) + b"\xff"))
        self.assertIn("control characters", self.problems(readme(self.table) + b"\r\n"))
        self.assertIn("control characters", self.problems(readme(self.table) + b"\x1b[31m"))
        self.assertIn("larger than", self.problems(readme(self.table) + b"x" * ce.MAX_README_BYTES))

    def test_table(self):
        self.assertIn("no file table", self.problems(readme({})))
        self.assertIn("not an image file name", self.problems(readme({"notes.txt": "a" * 64})))
        self.assertIn("twice", self.problems(readme(self.table, extra=f"| `{IMAGE_NAMES[0]}` | `{'b' * 64}` |\n")))
        many = {f"today_typical-day_loaded_en_fs{85 + i}_360x800_dark.webp": "a" * 64 for i in range(71)}
        self.assertIn("at most 70", self.problems(readme(many)))


class EvidenceTest(unittest.TestCase):
    def test_valid(self):
        report = run(evidence())
        self.assertEqual(report.errors, [])
        self.assertIn("not compared with the artifact", report.notices[0])

    def test_issue_folder(self):
        sub = "2026-12-20_49200000003_a1b2c3d_rings-200"
        files = evidence(top="000183-issue", sub=sub, kind="issues", number=183, sha="a1b2c3d" + "0" * 33,
                         run_id="49200000003")
        self.assertEqual(run(files).errors, [])

    def test_layout(self):
        image = webp()
        cases = {
            "evidence files live in": [added(f"{ROOT}/{TOP}/{IMAGE_NAMES[0]}", image)],
            "evidence files live in ": [added(f"{ROOT}/{TOP}/{SUB}/x/{IMAGE_NAMES[0]}", image)],
            "evidence files live in  ": [added(f"{TOP}/{SUB}/{IMAGE_NAMES[0]}", image)],
            "evidence files live in   ": [added(f"other/{TOP}/{SUB}/{IMAGE_NAMES[0]}", image)],
            "folders in evidence/ are": [added(f"{ROOT}/182-pr/{SUB}/{IMAGE_NAMES[0]}", image)],
            "folders in evidence/ are ": [added(f"{ROOT}/000000-pr/{SUB}/{IMAGE_NAMES[0]}", image)],
            "subfolders are": [added(f"{ROOT}/{TOP}/2026-12-13_today/{IMAGE_NAMES[0]}", image)],
        }
        for expected, files in cases.items():
            self.assertIn(expected.strip(), errors(run(files)))
        self.assertEqual(ROOT, "evidence")

    def test_dates(self):
        future = f"2026-12-21_{RUN_ID}_5b7a7c0_today-en-ar"
        self.assertIn("in the future", errors(run(evidence(sub=future))))
        self.assertIn("is not a date", errors(run(evidence(sub=f"2026-02-30_{RUN_ID}_5b7a7c0_today"))))

    def test_description_length(self):
        long = f"2026-12-13_{RUN_ID}_5b7a7c0_{'-'.join(['abcdefgh'] * 8)}"
        self.assertIn("longer than 64", errors(run(evidence(sub=long))))

    def test_new_subfolders_only(self):
        self.assertIn("already on main", errors(run(evidence(), base={f"{ROOT}/{TOP}/{SUB}/README.md"})))

    def test_one_top_level_folder_per_number(self):
        base = {"evidence/000182-issue/2026-12-01_48000000000_0000000_x/README.md"}
        self.assertIn("both 000182-pr and 000182-issue", errors(run(evidence(), base=base)))

    def test_one_subfolder_per_run(self):
        base = {f"{ROOT}/000180-pr/2026-12-01_{RUN_ID}_0000000_x/README.md"}
        self.assertIn(f"run {RUN_ID} has more than one subfolder", errors(run(evidence(), base=base)))
        other = f"2026-12-13_{RUN_ID}_5b7a7c0_today-other"
        self.assertIn("more than one subfolder", errors(run(evidence() + evidence(sub=other, seed=5))))

    def test_files(self):
        base = f"{ROOT}/{TOP}/{SUB}"
        self.assertIn("has no README.md", errors(run(evidence()[:-1])))
        self.assertIn("has no images", errors(run(evidence()[-1:])))
        self.assertIn("only README.md and images", errors(run(evidence() + [added(f"{base}/notes.txt", b"x")])))
        self.assertIn("only README.md and images", errors(run(evidence() + [added(f"{base}/readme.md", b"x")])))
        self.assertIn("not a plain file", errors(run(evidence() + [added(f"{base}/{IMAGE_NAMES[0][:-5]}x.webp", b"",
                                                                         regular=False)])))

    def test_limits(self):
        files = evidence()
        files[0] = added(files[0].path, webp(), size=ce.MAX_FILE_BYTES + 1)
        self.assertIn("at most 2097152 per file", errors(run(files)))
        names = [f"today_typical-day_loaded_en_fs{85 + i}_360x800_dark.webp" for i in range(71)]
        self.assertIn(f'"{ROOT}/{TOP}/{SUB}" has 71 images; at most 70 per run', errors(run(evidence(names=names))))
        files = []
        for i in range(17):
            sub = f"2026-12-13_{49100000010 + i}_5b7a7c0_today"
            subfolder = evidence(sub=sub, run_id=str(49100000010 + i), seed=i)
            subfolder[0] = added(subfolder[0].path, subfolder[0].read(), size=ce.MAX_FILE_BYTES)
            files += subfolder
        self.assertIn("per pull request", errors(run(files)))

    def test_render_bounds_and_one_run(self):
        names = ["today_typical-day_loaded_en_fs50_360x800_dark.webp",
                 "today_typical-day_loaded_en_fs100_100x800_dark.webp"]
        message = errors(run(evidence(names=names)))
        self.assertIn("fs50 is outside", message)
        self.assertIn("100x800 dp is outside", message)
        names = [IMAGE_NAMES[0], "week_typical-day_loaded_en_fs100_360x800_dark.webp"]
        self.assertIn("a run without sets has one screen, data set and state; the images mix 2",
                      errors(run(evidence(names=names))))

    def test_sets(self):
        today, week = IMAGE_NAMES[0], "week_typical-day_loaded_en_fs100_360x800_dark.webp"
        # Two sets may render the same screen: their settings are in README.md only.
        self.assertEqual(errors(run(evidence(names=[f"set1_{today}", f"set2_{week}", f"set3_{today}"]))), "")
        self.assertIn("set 2 has one screen, data set and state; the images mix 2",
                      errors(run(evidence(names=[f"set1_{today}", f"set2_{week}", f"set2_{today}"]))))
        self.assertIn("every image names its set", errors(run(evidence(names=[today, f"set2_{week}"]))))

    def test_provenance(self):
        files = evidence()
        files[0] = added(files[0].path, webp(seed=99))
        self.assertIn("does not match its SHA-256", errors(run(files)))
        extra = f"{ROOT}/{TOP}/{SUB}/today_typical-day_loaded_pl_fs100_360x800_dark.webp"
        self.assertIn("is not in the file table", errors(run(evidence() + [added(extra, webp(seed=7))])))
        files = evidence()
        files[0] = added(files[0].path, webp(after=b"EXIF" + struct.pack("<I", 2) + b"me"))
        self.assertIn("data after the VP8L chunk", errors(run(files)))

    def test_both_formats_are_checked_by_the_ending(self):
        names = {"webp": IMAGE_NAMES[0], "png": IMAGE_NAMES[1].replace(".webp", ".png")}
        for images, message in (
            ({"webp": webp(), "png": png()}, ""),
            ({"webp": png(), "png": png()}, "no WebP signature"),
            ({"webp": webp(), "png": webp()}, "no PNG signature"),
            ({"webp": webp(), "png": png(before_idat=(chunk(b"tEXt", b"Author\0me"),))}, "metadata chunk tEXt"),
        ):
            files = [added(f"{ROOT}/{TOP}/{SUB}/{names[kind]}", data) for kind, data in images.items()]
            table = {names[kind]: hashlib.sha256(data).hexdigest() for kind, data in images.items()}
            files.append(added(f"{ROOT}/{TOP}/{SUB}/README.md", readme(table)))
            with self.subTest(message):
                self.assertEqual(message == "", run(files).ok)
                self.assertIn(message, errors(run(files)))

    def test_deleted_images_are_fine(self):
        # A reviewer deleted one listed image from the PR: the rest is a subset of the table.
        files = evidence(names=IMAGE_NAMES + ["today_typical-day_loaded_pl_fs100_360x800_dark.webp"])
        del files[2]
        self.assertEqual(run(files).errors, [])

    def test_source_repository(self):
        self.assertIn("example/app#182 does not exist", errors(run(evidence(), github=FakeGitHub(kinds={}))))
        self.assertIn("is an issue: its folder is 000182-issue",
                      errors(run(evidence(), github=FakeGitHub(kinds={182: "issue"}))))
        transferred = FakeGitHub(kinds={182: ce.CheckError("example/app#182 was transferred")})
        self.assertIn("was transferred", errors(run(evidence(), github=transferred)))

    def test_size_budget(self):
        report = run(evidence(), github=FakeGitHub(size_kib=ce.BUDGET_WARN_KIB))
        self.assertEqual(report.errors, [])
        self.assertIn("1536 MiB", report.warnings[0])
        full = FakeGitHub(size_kib=ce.BUDGET_FAIL_KIB)
        self.assertIn("over the budget of 2048 MiB", errors(run(evidence(), github=full)))

    def test_artifact(self):
        files = evidence()
        images = {f.path.rsplit("/", 1)[1]: f.read() for f in files if f.path.endswith(".webp")}
        with tempfile.TemporaryDirectory() as tmp:
            directory = pathlib.Path(tmp, "dir")
            directory.mkdir()
            for name, data in images.items():
                (directory / name).write_bytes(data)
            archive = pathlib.Path(tmp, "artifact.zip")
            with zipfile.ZipFile(archive, "w") as z:
                for name, data in images.items():
                    z.writestr(name, data)
            for artifact in (directory, archive):
                report = run(files, artifacts={RUN_ID: artifact}, require_artifacts=True)
                self.assertEqual(report.errors, [], artifact)

            (directory / "today_typical-day_loaded_pl_fs100_360x800_dark.webp").write_bytes(webp(seed=3))
            self.assertIn("not listed: 1", errors(run(files, artifacts={RUN_ID: directory})))

            nested = pathlib.Path(tmp, "nested.zip")
            with zipfile.ZipFile(nested, "w") as z:
                z.writestr("sub/" + IMAGE_NAMES[0], b"x")
            self.assertIn("not a flat regular file", errors(run(files, artifacts={RUN_ID: nested})))
            linked = pathlib.Path(tmp, "linked.zip")
            with zipfile.ZipFile(linked, "w") as z:
                info = zipfile.ZipInfo(IMAGE_NAMES[0])
                info.external_attr = (0o120777) << 16
                z.writestr(info, b"/etc/passwd")
            self.assertIn("not a flat regular file", errors(run(files, artifacts={RUN_ID: linked})))
            link = pathlib.Path(tmp, "link")
            link.mkdir()
            (link / IMAGE_NAMES[0]).symlink_to(directory / IMAGE_NAMES[0])
            self.assertIn("not a regular file", errors(run(files, artifacts={RUN_ID: link})))
            twice = pathlib.Path(tmp, "twice.zip")
            with zipfile.ZipFile(twice, "w") as z, self.assertWarns(UserWarning):
                z.writestr(IMAGE_NAMES[0], images[IMAGE_NAMES[0]])
                z.writestr(IMAGE_NAMES[0], images[IMAGE_NAMES[0]])
            self.assertIn("appears twice", errors(run(files, artifacts={RUN_ID: twice})))
            crowded = pathlib.Path(tmp, "crowded.zip")
            with zipfile.ZipFile(crowded, "w") as z:
                for i in range(ce.MAX_ARTIFACT_FILES + 1):
                    z.writestr(f"{i}.webp", b"")
            self.assertIn("more than 200 files", errors(run(files, artifacts={RUN_ID: crowded})))
            corrupt = pathlib.Path(tmp, "corrupt.zip")
            with zipfile.ZipFile(corrupt, "w") as z:
                z.writestr(IMAGE_NAMES[0], images[IMAGE_NAMES[0]])
            data = bytearray(corrupt.read_bytes())
            start = data.index(b"RIFF")
            data[start + 20] ^= 1
            corrupt.write_bytes(bytes(data))
            self.assertIn("cannot be read", errors(run(files, artifacts={RUN_ID: corrupt})))
            missing = pathlib.Path(tmp, "x")
            self.assertIn("neither a directory nor a zip", errors(run(files, artifacts={RUN_ID: missing})))

        self.assertIn("no artifact of run", errors(run(files, require_artifacts=True)))

    def test_parse_artifacts(self):
        self.assertEqual(ce.parse_artifacts(["1=/a"]), {"1": pathlib.Path("/a")})
        for value in ("/a", "x=/a", "1=", "01=/a"):
            with self.assertRaises(ce.CheckError):
                ce.parse_artifacts([value])


class PullRequestTest(unittest.TestCase):
    @staticmethod
    def change(status, path, mode="100644"):
        return ce.Change(status, path, "000000" if status == "D" else mode, "0" * 40)

    def test_classify(self):
        new = self.change("A", f"{ROOT}/{TOP}/{SUB}/README.md")
        self.assertEqual(ce.classify([new]).kind, "evidence")
        self.assertEqual(ce.classify([self.change("M", "README.md")]).kind, "repository")
        self.assertEqual(ce.classify([]).kind, "repository")
        self.assertEqual(ce.classify([new, self.change("M", "AGENTS.md")]).kind, "mixed")
        removal = self.change("D", f"{ROOT}/000180-pr/{SUB}/{IMAGE_NAMES[0]}")
        self.assertEqual(ce.classify([removal]).kind, "repository")
        self.assertEqual(ce.classify([new, removal]).kind, "mixed")
        self.assertEqual(len(ce.classify([self.change("M", f"{ROOT}/000180-pr/{SUB}/README.md")]).modified_evidence), 1)
        # Anything in evidence/ counts as evidence, so a malformed folder is validated, not waved through.
        self.assertEqual(ce.classify([self.change("A", f"{ROOT}/182-pr/x.webp")]).kind, "evidence")
        self.assertEqual(ce.classify([self.change("A", f"{ROOT}/README.md")]).kind, "evidence")
        # Outside evidence/ nothing is evidence, also a number folder at the repository root: alone it is a
        # repository PR, next to new evidence the PR is mixed.
        root_level = self.change("A", f"{TOP}/{SUB}/{IMAGE_NAMES[0]}")
        self.assertEqual(ce.classify([self.change("A", f"{TOP}/{SUB}/README.md")]).kind, "repository")
        self.assertEqual(ce.classify([root_level]).kind, "repository")
        self.assertEqual(ce.classify([new, root_level]).kind, "mixed")
        # Deleting a number folder at the root and adding the same files in evidence/ is new evidence next to a
        # deletion: mixed.
        deleted = self.change("D", f"{TOP}/{SUB}/README.md")
        self.assertEqual(ce.classify([deleted, self.change("A", f"{ROOT}/{TOP}/{SUB}/README.md")]).kind, "mixed")

    def test_parse_raw_diff(self):
        out = (f":000000 100644 {'0' * 40} {'a' * 40} A\0{ROOT}/{TOP}/{SUB}/README.md\0"
               f":100644 000000 {'b' * 40} {'0' * 40} D\0odd\nname\0").encode()
        self.assertEqual(ce.parse_raw_diff(out), [
            ce.Change("A", f"{ROOT}/{TOP}/{SUB}/README.md", "100644", "a" * 40),
            ce.Change("D", "odd\nname", "000000", "0" * 40),
        ])
        self.assertEqual(ce.parse_raw_diff(b""), [])

    def check(self, changes, blobs=None, base=()):
        blobs = blobs or {}

        def fake_git(repo, *args):
            if args[:2] == ("cat-file", "-s"):
                return str(len(blobs[args[2]])).encode()
            if args[:2] == ("cat-file", "blob"):
                return blobs[args[2]]
            raise AssertionError(args)

        with mock.patch.object(ce, "changed_paths", return_value=changes), \
                mock.patch.object(ce, "tree_paths", return_value=set(base)), \
                mock.patch.object(ce, "git", side_effect=fake_git):
            return ce.check_pull_request(pathlib.Path("."), "a" * 40, "b" * 40, FakeGitHub(), SOURCE, MEDIA,
                                         today=TODAY)

    def test_evidence_pr(self):
        blobs, changes = {}, []
        for i, file in enumerate(evidence()):
            blob = f"{i:040x}"
            blobs[blob] = file.read()
            changes.append(ce.Change("A", file.path, "100644", blob))
        report = self.check(changes, blobs)
        self.assertEqual(report.errors, [])
        self.assertIn("Evidence PR", report.notices[-1])
        changes[0] = ce.Change("A", changes[0].path, "120000", changes[0].blob)
        self.assertIn("not a plain file", errors(self.check(changes, blobs)))
        changes[0] = ce.Change("A", changes[0].path, "160000", changes[0].blob)
        self.assertIn("not a plain file", errors(self.check(changes, blobs)))

    def test_repository_pr(self):
        report = self.check([self.change("M", "README.md"), self.change("A", "tools/x.py")])
        self.assertTrue(report.ok)
        self.assertIn("Repository PR: 2", report.notices[0])
        report = self.check([self.change("D", f"{ROOT}/000180-pr/{SUB}/{IMAGE_NAMES[0]}")])
        self.assertTrue(report.ok)
        self.assertIn("removal procedure", report.notices[1])

    def test_root_level_number_folder(self):
        """A number folder at the repository root is not evidence: a PR that also adds evidence fails as mixed,
        and so does one that moves evidence from the root into evidence/."""
        root_level = self.change("A", f"{TOP}/{SUB}/{IMAGE_NAMES[0]}")
        self.assertIn("evidence PRs and repository PRs are separate",
                      errors(self.check([root_level, self.change("A", f"{ROOT}/{TOP}/{SUB}/README.md")])))
        moved = [self.change("D", f"{TOP}/{SUB}/README.md"), self.change("A", f"{ROOT}/{TOP}/{SUB}/README.md")]
        self.assertIn("adds evidence (1 files) and changes other files (1)", errors(self.check(moved)))

    def test_mixed_and_modified(self):
        new, old = f"{ROOT}/{TOP}/{SUB}/README.md", f"{ROOT}/000180-pr/{SUB}/{IMAGE_NAMES[0]}"
        self.assertIn("evidence PRs and repository PRs are separate",
                      errors(self.check([self.change("A", new), self.change("M", "AGENTS.md")])))
        self.assertIn("changed in place", errors(self.check([self.change("M", old)])))
        self.assertIn("changed in place", errors(self.check([self.change("T", old)])))

    def test_revisions_are_full_shas(self):
        with self.assertRaisesRegex(ce.CheckError, "not a full commit SHA"):
            ce.check_pull_request(pathlib.Path("."), "main", "b" * 40, FakeGitHub(), SOURCE, MEDIA)


class DirectoryTest(unittest.TestCase):
    def test_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for file in evidence():
                path = root / file.path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(file.read())
            def check(base=frozenset()):
                return ce.check_directory(root, set(base), FakeGitHub(), SOURCE, MEDIA, today=TODAY)

            self.assertEqual(check().errors, [])
            self.assertIn("already on main", errors(check({f"{ROOT}/{TOP}/{SUB}/README.md"})))
            folder = root / ROOT / TOP / SUB
            (folder / "link.webp").symlink_to(folder / IMAGE_NAMES[0])
            self.assertIn("not a plain file", errors(check()))
            (root / TOP).mkdir()
            (root / TOP / "notes.txt").write_text("x")
            self.assertIn(f'"{TOP}/notes.txt" is outside evidence/', errors(check()))

    def test_base_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "tree.json")
            path.write_text(json.dumps({"truncated": False, "tree": [
                {"path": "README.md", "type": "blob"}, {"path": TOP, "type": "tree"}]}))
            self.assertEqual(ce.base_paths_from_tree(path), {"README.md"})
            path.write_text(json.dumps({"truncated": True, "tree": []}))
            with self.assertRaises(ce.CheckError):
                ce.base_paths_from_tree(path)


class PullInfoTest(unittest.TestCase):
    head = "c" * 40
    pull: ClassVar[dict] = {"number": 7, "title": "test(evidence): today (example/app#182)", "state": "open",
                            "base": {"sha": "d" * 40, "ref": "main"}, "head": {"sha": head}}

    def info(self, event_name, event):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "event.json")
            path.write_text(json.dumps(event))
            return ce.pull_info(event_name, path)

    def test_pull_request_event(self):
        info = self.info("pull_request", {"pull_request": self.pull})
        self.assertEqual(info, {"number": 7, "title": self.pull["title"], "base": "d" * 40, "head": self.head})
        with self.assertRaisesRegex(ce.CheckError, "not a full commit SHA"):
            self.info("pull_request", {"pull_request": dict(self.pull, head={"sha": "main"})})

    def test_other_events(self):
        for event_name in ("workflow_dispatch", "push", ""):
            with self.subTest(event_name=event_name), self.assertRaisesRegex(ce.CheckError, "unsupported event"):
                self.info(event_name, {"inputs": {"number": "7"}})


class GitHubClientTest(unittest.TestCase):
    """The REST client against a local server: redirects are refused, not followed."""

    answers: ClassVar[dict] = {
        "/repos/example/app/issues/182": (200, {"number": 182, "html_url": "https://github.com/example/app/pull/182",
                                                "pull_request": {}}),
        "/repos/example/app/issues/183": (200, {"number": 183,
                                                "html_url": "https://github.com/example/app/issues/183"}),
        "/repos/example/app/issues/184": (301, {}),
        "/repos/example/app/issues/185": (200, {"number": 185, "html_url": "https://github.com/other/app/issues/185"}),
        "/repos/example/app-media": (200, {"size": 1234}),
    }

    @classmethod
    def setUpClass(cls):
        answers = cls.answers

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, body = answers.get(self.path, (404, {"message": "Not Found"}))
                self.send_response(status)
                if status == 301:
                    self.send_header("Location", "/repos/example/app/issues/183")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.github = ce.GitHub(api_url=f"http://127.0.0.1:{cls.server.server_port}")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_item_kind(self):
        self.assertEqual(self.github.item_kind(SOURCE, 182), "pr")
        self.assertEqual(self.github.item_kind(SOURCE, 183), "issue")
        self.assertIsNone(self.github.item_kind(SOURCE, 999))
        with self.assertRaisesRegex(ce.CheckError, "transferred"):
            self.github.item_kind(SOURCE, 184)
        with self.assertRaisesRegex(ce.CheckError, "another repository"):
            self.github.item_kind(SOURCE, 185)

    def test_repository_size(self):
        self.assertEqual(self.github.repository_size_kib(MEDIA), 1234)
        with self.assertRaises(ce.CheckError):
            self.github.repository_size_kib("example/missing")


def publish_run(run_id=int(RUN_ID), **changes):
    run = {"id": run_id, "repository": {"full_name": MEDIA}, "head_repository": {"full_name": MEDIA},
           "path": ce.PUBLISH_WORKFLOW, "event": "workflow_dispatch", "head_branch": "main", "head_sha": "c" * 40}
    run.update(changes)
    return run


def artifact_answer(run_id=int(RUN_ID), artifact_id=7, **changes):
    artifact = {"id": artifact_id, "name": f"{ce.ARTIFACT_PREFIX}{run_id}", "size_in_bytes": 100, "expired": False,
                "workflow_run": {"id": run_id}}
    artifact.update(changes)
    return {"total_count": 1, "artifacts": [artifact]}


class ArtifactClientTest(unittest.TestCase):
    """Run provenance and artifact downloads against a local server: the zip address comes as a redirect and is
    fetched without the token."""

    zip_bytes = b"PK-synthetic-zip"
    seen_authorization: ClassVar[dict] = {}

    @classmethod
    def setUpClass(cls):
        test = cls
        answers = {
            f"/repos/{MEDIA}/actions/runs/{RUN_ID}": (200, publish_run()),
            f"/repos/{MEDIA}/actions/runs/1": (200, publish_run(1, path=".github/workflows/checks.yml")),
            f"/repos/{MEDIA}/actions/runs/2": (200, publish_run(2, event="push", head_branch="feature")),
            f"/repos/{MEDIA}/actions/runs/3": (200, publish_run(3, repository={"full_name": "other/repo"})),
            f"/repos/{MEDIA}/actions/runs/4": (200, publish_run(4, head_repository={"full_name": "fork/repo"})),
            f"/repos/{MEDIA}/actions/runs/5": (200, publish_run(5, path=f"{ce.PUBLISH_WORKFLOW}@refs/heads/main")),
            f"/repos/{MEDIA}/actions/runs/7": (200, publish_run(7, head_sha="main")),
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.seen_authorization[self.path] = self.headers.get("Authorization")
                path = self.path.split("?")[0]
                if path == f"/repos/{MEDIA}/actions/artifacts/7/zip":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/blob/7.zip")
                    self.end_headers()
                    return
                if path == f"/repos/{MEDIA}/actions/artifacts/8/zip":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/blob/big.zip")
                    self.end_headers()
                    return
                if path == "/blob/7.zip":
                    body = test.zip_bytes
                elif path == "/blob/big.zip":
                    body = b"x" * (ce.MAX_ARTIFACT_BYTES + 1)
                else:
                    status, answer = answers.get(path, (404, {}))
                    body = json.dumps(answer).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.github = ce.GitHub(token="t0ken", api_url=f"http://127.0.0.1:{cls.server.server_port}")
        cls.github.download_schemes = ("http",)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_publish_run(self):
        self.assertEqual(self.github.publish_run(MEDIA, RUN_ID)["id"], int(RUN_ID))
        self.assertEqual(self.github.publish_run(MEDIA, "5")["id"], 5)
        for run_id, message in (("1", "not a run of"), ("2", "workflow_dispatch on main"),
                                ("3", "another repository"), ("4", "fork"), ("6", "not a run of"),
                                ("7", "no commit")):
            with self.subTest(run_id=run_id), self.assertRaisesRegex(ce.CheckError, message):
                self.github.publish_run(MEDIA, run_id)

    def test_run_artifact(self):
        cases = [
            ({}, None),
            ({"expired": True}, "expired"),
            ({"workflow_run": {"id": 1}}, "another run"),
            ({"size_in_bytes": ce.MAX_ARTIFACT_BYTES + 1}, "larger"),
            ({"name": "other"}, "0 artifacts"),
        ]
        for changes, message in cases:
            with self.subTest(changes=changes), mock.patch.object(
                    self.github, "get", return_value=(200, artifact_answer(**changes))):
                if message is None:
                    self.assertEqual(self.github.run_artifact(MEDIA, RUN_ID)["id"], 7)
                else:
                    with self.assertRaisesRegex(ce.CheckError, message):
                        self.github.run_artifact(MEDIA, RUN_ID)
        with mock.patch.object(self.github, "get", return_value=(404, {})), \
                self.assertRaisesRegex(ce.CheckError, "cannot be listed"):
            self.github.run_artifact(MEDIA, RUN_ID)

    def test_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.github.download_artifact(MEDIA, {"id": 7}, pathlib.Path(tmp) / "a.zip")
            self.assertEqual(path.read_bytes(), self.zip_bytes)
            # The token goes to the API, never to the download address.
            self.assertEqual(self.seen_authorization[f"/repos/{MEDIA}/actions/artifacts/7/zip"], "Bearer t0ken")
            self.assertIsNone(self.seen_authorization["/blob/7.zip"])
            with self.assertRaisesRegex(ce.CheckError, "larger"):
                self.github.download_artifact(MEDIA, {"id": 8}, pathlib.Path(tmp) / "b.zip")
            with self.assertRaisesRegex(ce.CheckError, "without a download address"):
                self.github.download_artifact(MEDIA, {"id": 9}, pathlib.Path(tmp) / "c.zip")
            https_only = ce.GitHub(api_url=self.github.api_url)
            with self.assertRaisesRegex(ce.CheckError, "not HTTPS"):
                https_only.download_artifact(MEDIA, {"id": 7}, pathlib.Path(tmp) / "d.zip")



class FetchArtifactsTest(unittest.TestCase):
    RUN_COMMIT = "c" * 40

    def fetch(self, changes, on_main=True, tmp="/tmp/x"):
        github = mock.Mock()
        github.publish_run.side_effect = lambda media, run_id: publish_run(int(run_id), head_sha=self.RUN_COMMIT)
        github.run_artifact.side_effect = lambda media, run_id: artifact_answer(int(run_id))["artifacts"][0]
        github.download_artifact.side_effect = lambda media, artifact, destination: destination
        with mock.patch.object(ce, "changed_paths", return_value=changes), \
                mock.patch.object(ce, "is_ancestor", return_value=on_main) as is_ancestor:
            found = ce.fetch_artifacts(pathlib.Path("."), "a" * 40, "b" * 40, github, MEDIA, pathlib.Path(tmp))
        return found, github, is_ancestor

    def evidence_changes(self):
        other = "2026-12-14_49100000009_5b7a7c0_week-en"
        changes = [ce.Change("A", f"{ROOT}/{TOP}/{SUB}/{name}", "100644", "0" * 40)
                   for name in (*IMAGE_NAMES, "README.md")]
        changes.append(ce.Change("A", f"{ROOT}/{TOP}/{other}/README.md", "100644", "0" * 40))
        changes.append(ce.Change("A", f"{ROOT}/{TOP}/bad-name/README.md", "100644", "0" * 40))
        return changes

    def test_evidence_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            found, github, is_ancestor = self.fetch(self.evidence_changes(), tmp=f"{tmp}/artifacts")
            self.assertEqual(found, {run_id: pathlib.Path(tmp, "artifacts", f"{run_id}.zip")
                                     for run_id in (RUN_ID, "49100000009")})
        self.assertEqual(github.download_artifact.call_count, 2)
        is_ancestor.assert_called_with(pathlib.Path("."), self.RUN_COMMIT, "a" * 40)

    def test_run_not_on_main(self):
        # A run started from a tag named main reports head_branch main; its commit is not on main.
        with self.assertRaisesRegex(ce.CheckError, "not on main"):
            self.fetch(self.evidence_changes(), on_main=False)

    def test_other_prs_need_none(self):
        for changes in ([ce.Change("M", "README.md", "100644", "0" * 40)],
                        [ce.Change("A", f"{ROOT}/{TOP}/{SUB}/README.md", "100644", "0" * 40),
                         ce.Change("M", "AGENTS.md", "100644", "0" * 40)]):
            found, github, _ = self.fetch(changes)
            self.assertEqual(found, {})
            github.publish_run.assert_not_called()
            github.download_artifact.assert_not_called()

    def test_is_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.run(["git", "-C", tmp, *args], check=True, capture_output=True,
                                      text=True).stdout.strip()

            git("init", "-q", "-b", "main")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty",
                "-m", "first")
            first = git("rev-parse", "HEAD")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty",
                "-m", "second")
            second = git("rev-parse", "HEAD")
            git("checkout", "-q", "--detach", first)
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-q", "--allow-empty",
                "-m", "tagged")
            tagged = git("rev-parse", "HEAD")
            repo = pathlib.Path(tmp)
            self.assertTrue(ce.is_ancestor(repo, first, second))
            self.assertTrue(ce.is_ancestor(repo, second, second))
            self.assertFalse(ce.is_ancestor(repo, tagged, second))
            self.assertFalse(ce.is_ancestor(repo, "d" * 40, second))
        with self.assertRaises(ce.CheckError):
            ce.fetch_artifacts(pathlib.Path("."), "main", "b" * 40, mock.Mock(), MEDIA, pathlib.Path("/tmp/x"))


class GitHistoryTest(unittest.TestCase):
    """Pull requests in real git repositories, generated here: an `origin` that keeps every pull request's head
    under refs/pull/<n>/head, as GitHub does, and clones of it as the checks' checkout. After a squash merge the
    head branch is deleted and main moves on, so a new clone lacks the head; the check fetches it by SHA and gives
    the same result as before the merge."""

    SUB2 = "2026-12-14_49100000002_5b7a7c0_week-en"

    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = self.tmp / "origin.git"
        self.work = self.tmp / "work"
        self.pulls = 0
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        # GitHub serves any commit of the repository by SHA, also one only a pull request ref holds.
        self.git(self.origin, "config", "uploadpack.allowReachableSHA1InWant", "true")
        self.git(self.tmp, "init", "-q", "-b", "main", str(self.work))
        self.git(self.work, "remote", "add", "origin", str(self.origin))
        self.write("README.md", b"# Media\n")
        self.write("tools/check.py", b"print()\n")
        self.base = self.commit("ci: start")
        self.git(self.work, "push", "-q", "origin", "main")

    @staticmethod
    def git(repo, *args) -> str:
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", "commit.gpgsign=false", *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, path, data: bytes, executable=False):
        file = self.work / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        file.chmod(0o755 if executable else 0o644)

    def commit(self, message) -> str:
        self.git(self.work, "add", "-A")
        self.git(self.work, "commit", "-q", "--allow-empty", "-m", message)
        return self.git(self.work, "rev-parse", "HEAD")

    def pull_request(self, change, branch=None) -> tuple[str, str]:
        """A pull request from the current main: `change` edits the work tree; its head is pushed to
        refs/pull/<n>/head and, with `branch`, to that branch. Returns base and head."""
        self.git(self.work, "checkout", "-q", "main")
        base = self.git(self.work, "rev-parse", "HEAD")
        self.git(self.work, "checkout", "-q", "--detach")
        change()
        head = self.commit("test(evidence): change")
        self.pulls += 1
        self.git(self.work, "push", "-q", "origin", f"HEAD:refs/pull/{self.pulls}/head")
        if branch:
            self.git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        self.git(self.work, "checkout", "-q", "main")
        return base, head

    def add_evidence(self, files):
        for file in files:
            self.write(file.path, file.read())

    def clone(self, name) -> pathlib.Path:
        """A checkout like the checks' one: every branch of origin, no pull request refs."""
        path = self.tmp / name
        self.git(self.tmp, "clone", "-q", "--no-local", str(self.origin), str(path))
        return path

    def check(self, repo, base, head, **kwargs) -> ce.Report:
        return ce.check_pull_request(repo, base, head, FakeGitHub(), SOURCE, MEDIA, today=TODAY, **kwargs)

    def merge(self, head):
        """Squash merges `head` into main, moves main on and deletes the branch, as after a merged pull request."""
        self.git(self.work, "checkout", "-q", "main")
        self.git(self.work, "read-tree", "-u", "--reset", head)
        self.commit("test(evidence): squash")
        self.write("README.md", b"# Media, later\n")
        self.commit("docs: later")
        self.git(self.work, "push", "-q", "origin", "main")

    def test_same_result_after_merge(self):
        base, head = self.pull_request(lambda: self.add_evidence(evidence()), branch="evidence")
        opened = self.clone("open")
        self.assertTrue(ce.has_commit(opened, head))
        before = self.check(opened, base, head)
        self.assertEqual(before.errors, [])
        self.assertIn("Evidence PR: 3 file(s) valid.", before.notices)

        self.merge(head)
        self.git(self.work, "push", "-q", "origin", "--delete", "evidence")
        merged = self.clone("merged")
        self.assertFalse(ce.has_commit(merged, head))
        with self.assertRaises(ce.CheckError):
            ce.git(merged, "diff", "--raw", f"{base}...{head}")
        after = self.check(merged, base, head)
        self.assertEqual((after.errors, after.warnings, after.notices),
                         (before.errors, before.warnings, before.notices))
        self.assertTrue(ce.has_commit(merged, head))

        # The artifacts step: the run's commit is checked against the history of base.
        github = mock.Mock()
        github.publish_run.return_value = publish_run(head_sha=base)
        github.run_artifact.return_value = artifact_answer()["artifacts"][0]
        github.download_artifact.side_effect = lambda media, artifact, destination: destination
        found = ce.fetch_artifacts(self.clone("artifacts"), base, head, github, MEDIA, self.tmp / "zips")
        self.assertEqual(found, {RUN_ID: self.tmp / "zips" / f"{RUN_ID}.zip"})
        github.publish_run.return_value = publish_run(head_sha=head)
        with self.assertRaisesRegex(ce.CheckError, "not on main"):
            ce.fetch_artifacts(self.clone("artifacts2"), base, head, github, MEDIA, self.tmp / "zips")

    def test_pull_info_fetches_the_commits(self):
        base, head = self.pull_request(lambda: self.add_evidence(evidence()))
        repo = self.clone("checkout")
        self.assertFalse(ce.has_commit(repo, head))
        event = self.tmp / "event.json"
        event.write_text(json.dumps({"pull_request": {"number": 1, "title": "t", "base": {"sha": base},
                                                      "head": {"sha": head}}}))
        environment = {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event),
                       "SOURCE_REPOSITORY": SOURCE, "MEDIA_REPOSITORY": MEDIA}
        with mock.patch.dict(ce.os.environ, environment), mock.patch("sys.stdout"):
            self.assertEqual(ce.main(["pull-info", "--output", str(self.tmp / "pull.json"), "--repo", str(repo)]), 0)
        self.assertTrue(ce.has_commit(repo, head))
        self.assertIn(head, self.git(repo, "log", "--format=%H", f"{base}..{head}"))

    def test_missing_commits_fail(self):
        repo = self.clone("checkout")
        with self.assertRaises(ce.CheckError):
            ce.ensure_commits(repo, self.base, "e" * 40)
        with self.assertRaises(ce.CheckError):
            self.check(repo, self.base, "e" * 40)
        for rev in ("main", self.base[:12], self.base.upper()):
            with self.subTest(rev), self.assertRaisesRegex(ce.CheckError, "not a full commit SHA"):
                ce.ensure_commits(repo, rev)
        # A SHA that origin serves but that is no commit: the fetch succeeds, the commit is still missing.
        tree = self.git(repo, "rev-parse", f"{self.base}^{{tree}}")
        with self.assertRaisesRegex(ce.CheckError, "cannot be fetched"):
            ce.ensure_commits(repo, tree)
        self.git(repo, "remote", "remove", "origin")
        with self.assertRaises(ce.CheckError):
            ce.ensure_commits(repo, "f" * 40)

    def test_changes_from_git(self):
        """Each kind of change of a pull request reaches the check from a checkout that lacks its head."""
        _, head = self.pull_request(lambda: self.add_evidence(evidence()))
        self.merge(head)
        old = f"{ROOT}/{TOP}/{SUB}"
        new = evidence(sub=self.SUB2, run_id="49100000002")
        image = new[0].path

        def symlink():
            self.add_evidence(new)
            (self.work / image).unlink()
            (self.work / image).symlink_to(pathlib.Path(new[1].path).name)

        def executable():
            self.add_evidence(new)
            (self.work / image).chmod(0o755)

        def unlisted():
            self.add_evidence(new)
            self.write(f"{ROOT}/{TOP}/{self.SUB2}/today_typical-day_loaded_pl_fs100_360x800_dark.webp", webp(seed=9))

        def type_change():
            (self.work / old / IMAGE_NAMES[0]).unlink()
            (self.work / old / IMAGE_NAMES[0]).symlink_to(IMAGE_NAMES[1])

        cases = [
            ("symbolic link", symlink, "not a plain file"),
            ("executable", executable, "not a plain file"),
            ("unlisted image", unlisted, "is not in the file table"),
            ("modified evidence", lambda: self.write(f"{old}/README.md", b"# Changed\n"), "changed in place"),
            ("type change", type_change, "changed in place"),
            ("file added to a subfolder on main",
             lambda: self.write(f"{old}/today_typical-day_loaded_pl_fs100_360x800_dark.webp", webp(seed=9)),
             "already on main"),
            ("mixed", lambda: (self.add_evidence(new), self.write("tools/check.py", b"print(1)\n")),
             "evidence PRs and repository PRs are separate"),
        ]
        for name, change, message in cases:
            with self.subTest(name):
                base, head = self.pull_request(change)
                self.assertIn(message, errors(self.check(self.clone(f"c{self.pulls}"), base, head)))

        base, head = self.pull_request(lambda: (self.work / old / IMAGE_NAMES[0]).unlink())
        report = self.check(self.clone("removal"), base, head)
        self.assertTrue(report.ok)
        self.assertIn("removal procedure", report.notices[1])
        base, head = self.pull_request(lambda: self.add_evidence(new))
        report = self.check(self.clone("valid"), base, head)
        self.assertEqual(report.errors, [])


class NoCacheTest(unittest.TestCase):
    def test_refused(self):
        cases = {
            "actions/cache": "steps:\n  - uses: actions/cache@0123 # v4\n    with:\n      path: x\n",
            "actions/cache ": "steps:\n  - uses: actions/cache/restore@0123\n",
            "cache: npm": "steps:\n  - uses: actions/setup-node@0123\n    with:\n      cache: npm\n"
                          "      package-manager-cache: false\n",
            "cache: pip": "steps:\n  - uses: actions/setup-python@0123\n    with:\n      cache: 'pip'\n",
            "cache: gradle": "steps:\n  - uses: actions/setup-java@0123\n"
                             "    with: {distribution: temurin, cache: gradle}\n",
            "setup-gradle without cache-disabled": "steps:\n  - uses: gradle/actions/setup-gradle@0123\n",
            "setup-gradle without cache-disabled ": "steps:\n  - uses: gradle/actions/setup-gradle@0123\n"
                                                    "    with:\n      cache-disabled: false\n",
            "setup-go without cache: false": "steps:\n  - uses: actions/setup-go@0123\n",
            "setup-node without package-manager-cache": "steps:\n  - uses: actions/setup-node@0123\n",
        }
        for expected, text in cases.items():
            problems = ce.check_no_cache(text)
            self.assertTrue(any(expected.strip() in p for p in problems), (expected, problems))

    def test_steps_are_separate(self):
        text = (
            "jobs:\n  a:\n    steps:\n"
            "      - name: Gradle\n        uses: gradle/actions/setup-gradle@0123\n"
            "      - uses: actions/setup-java@0123\n        with:\n          cache-disabled: true\n"
        )
        self.assertEqual(ce.check_no_cache(text), ["line 5: setup-gradle without cache-disabled: true"])

    def test_allowed(self):
        text = (
            "# Never actions/cache here.\njobs:\n  a:\n    steps:\n"
            "      - uses: gradle/actions/setup-gradle@0123  # cache: no\n"
            "        with:\n          cache-disabled: true\n"
            "      - name: Go\n        uses: actions/setup-go@0123\n        with:\n          cache: false\n"
            "      - uses: actions/setup-node@0123\n        with:\n          package-manager-cache: false\n"
            "      - uses: actions/checkout@0123\n        with:\n          persist-credentials: false\n"
        )
        self.assertEqual(ce.check_no_cache(text), [])

    def test_repository_workflows(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        report = ce.check_workflows(root)
        self.assertEqual(report.errors, [])
        self.assertNotIn("in 0 workflow", report.notices[0])

    def test_action_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            action = pathlib.Path(tmp, ".github/actions/x/action.yml")
            action.parent.mkdir(parents=True)
            action.write_text("runs:\n  steps:\n    - uses: actions/cache@0123\n")
            other = pathlib.Path(tmp, "actions/y/action.yaml")
            other.parent.mkdir(parents=True)
            other.write_text(action.read_text())
            ignored = pathlib.Path(tmp, ".git/z/action.yml")
            ignored.parent.mkdir(parents=True)
            ignored.write_text(action.read_text())
            message = errors(ce.check_workflows(pathlib.Path(tmp)))
            self.assertIn(".github/actions/x/action.yml", message)
            self.assertIn("actions/y/action.yaml", message)
            self.assertNotIn(".git/z", message)


class ReportTest(unittest.TestCase):
    def test_annotations_are_escaped(self):
        report = ce.Report(errors=["a\n::warning::b%"])
        lines = []

        class Out:
            def write(self, text):
                lines.append(text)

        with mock.patch.dict(ce.os.environ, {"GITHUB_ACTIONS": "true"}):
            report.print(Out())
        self.assertEqual("".join(lines), "::error::a%0A::warning::b%25\n")

    def test_show_escapes(self):
        self.assertEqual(ce.show("a\nb"), '"a\\nb"')


if __name__ == "__main__":
    unittest.main()
