# SPDX-FileCopyrightText: 2026 Bartłomiej Krukowski and the Saltboard contributors
# SPDX-License-Identifier: Apache-2.0

"""The one validator of the QA media repository: Python standard library only.

It holds every rule for evidence (folder and file names, image structure and metadata, limits, provenance, the
repository size budget) and is used by the required check ("Evidence structure" in `.github/workflows/checks.yml`)
and by the job that publishes evidence, so the rules exist once. Commands:

- `pull-info --output FILE`: writes the number, title, base and head of the pull request a `pull_request` check run
  is for, as JSON, from the event, and fetches its base and head commits when the checkout lacks them (after the
  merge the head is no longer on a branch).
- `pull-request --base REV --head REV`: classifies the changes of a pull request (merge base of `REV`s to `--head`)
  as an evidence PR or a repository PR, fails a PR that mixes both and validates the evidence of an evidence PR.
  `pull-request` and `artifacts` fetch commits the checkout lacks by SHA from `origin`, so a pull request gets the
  same result before and after its merge.
- `directory --root DIR`: validates the evidence below `DIR` (laid out like the repository, so in `DIR/evidence/`)
  as new evidence, for the publish job before it pushes anything. `--base-tree-json FILE` takes the repository's
  tree (`GET /repos/{media}/git/trees/main?recursive=1`) so subfolders and run ids already on `main` are refused too.
- `artifacts --base REV --head REV --directory DIR --output FILE`: for an evidence PR, downloads the artifact of the
  run named by each new subfolder into `DIR` and writes one `RUN_ID=PATH` line per run to `FILE`. The run must be a
  run of this repository's Publish evidence workflow (`.github/workflows/publish-evidence.yml`) started on `main`,
  at a commit on the history of `--base`.
- `workflows [--root DIR]`: fails when a workflow or action of the repository uses an Actions cache.

`pull-request` and `directory` take `--artifact RUN_ID=PATH` (repeatable): the image artifact of that run, as the zip
the REST API serves or as an extracted directory. With it, the SHA-256 list in the subfolder's `README.md` must
equal the artifact; without it, only the files in the folder are checked against the list, unless
`--require-artifacts` makes a missing artifact an error.

The repositories come from the environment variables `SOURCE_REPOSITORY` and `MEDIA_REPOSITORY` (the workflows name
them once, in their top-level `env`). `GITHUB_TOKEN` is sent to the REST API when set; it needs no write access.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
import stat
import struct
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Iterable

# Limits (README.md, "Limits").
MAX_IMAGES_PER_SUBFOLDER = 70
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PR_BYTES = 32 * 1024 * 1024
MAX_README_BYTES = 64 * 1024
# Repository size budget in KiB, as the REST API reports `size`.
BUDGET_WARN_KIB = 1536 * 1024
BUDGET_FAIL_KIB = 2048 * 1024
# Bounds of the render (QaRequest/QaSystemSettings in saltboard/saltboard): font scale in percent and the window in dp.
FONT_PERCENT = range(85, 201)
WINDOW_DP = range(240, 2401)
# The longest side of an image in px: the largest window at the highest density (xxxhdpi, 4 px per dp).
MAX_SIDE_PX = 4 * WINDOW_DP[-1]
# The longest description part of a subfolder name.
MAX_DESCRIPTION_LENGTH = 64
# The most files an artifact may hold (the render's own limit, MAX_CASES in QaRequest.kt).
MAX_ARTIFACT_FILES = 200
# Images larger than this when decoded are refused.
MAX_DECODED_BYTES = 256 * 1024 * 1024
# The largest artifact zip that is downloaded: the evidence of one run never exceeds MAX_PR_BYTES, plus room for the
# zip's own headers.
MAX_ARTIFACT_BYTES = MAX_PR_BYTES + 1024 * 1024

# The workflow whose runs render and publish evidence, and the name of the image artifact of run <id>: the render
# workflow uploads it under the name the publish workflow passes in.
PUBLISH_WORKFLOW = ".github/workflows/publish-evidence.yml"
ARTIFACT_PREFIX = "qa-screenshots-"

API_URL = "https://api.github.com"
README = "README.md"
# The one top-level folder that holds all evidence: evidence/NNNNNN-<pr|issue>/<subfolder>/<file>.
EVIDENCE_ROOT = "evidence"

_WORD = r"[a-z0-9]+(?:-[a-z0-9]+)*"
# A number folder in evidence/.
NUMBER_FOLDER = re.compile(r"(?P<number>[0-9]{6})-(?P<kind>pr|issue)")
SUBFOLDER = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})_(?P<run_id>[1-9][0-9]{0,19})_(?P<sha7>[0-9a-f]{7})"
    rf"_(?P<description>{_WORD})"
)
# The longest image name: longer than any the render makes. It bounds what the patterns run on, because the names come
# from an artifact that untrusted code may have written.
MAX_IMAGE_NAME_LENGTH = 200
IMAGE = re.compile(
    rf"(?=.{{1,{MAX_IMAGE_NAME_LENGTH}}}\Z)(?:set(?P<set>[1-9])_)?(?P<screen>{_WORD})_(?P<data_set>{_WORD})_(?P<state>{_WORD})"
    r"_(?P<language>[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)_fs(?P<font>[0-9]{2,3})"
    r"_(?P<width>[0-9]{3,4})x(?P<height>[0-9]{3,4})_(?P<theme>light|dark)"
    rf"(?:_at-(?P<scroll>{_WORD}))?\.(?P<format>webp|png)"
)
# The image name grammar in words, for messages; `set<n>_` names the set of settings in a run of several,
# `_at-<position>` a scroll position other than the top, or the share choices of a share image.
IMAGE_GRAMMAR = ("[set<n>_]<screen>_<data set>_<state>_<language>_fs<font>_<W>x<H>_<theme>[_at-<position>].webp or .png "
                 f"(at most {MAX_IMAGE_NAME_LENGTH} characters)")
PULL_NUMBER = re.compile(r"[1-9][0-9]{0,5}")
FULL_SHA = re.compile(r"[0-9a-f]{40}")
# One row of the file table in a subfolder README.md: | `<file name>` | `<SHA-256>` |
HASH_ROW = re.compile(r"\| `(?P<name>[^`|]+)` \| `(?P<sha256>[0-9a-f]{64})` \|")
# Anything a Markdown renderer may turn into a link or an image source: a URL with a scheme (any case), a
# protocol-relative `//host` and a `www.` autolink.
_URL_CHAR = r"[^\s<>()\[\]`\"']"
LINK = re.compile(
    rf"(?i)\b[a-z][a-z0-9+.-]*://{_URL_CHAR}*|(?<![\w:/])//{_URL_CHAR}+|\bwww\.{_URL_CHAR}+"
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Chunks that describe the file rather than its pixels: refused by name.
METADATA_CHUNKS = {b"tEXt", b"iTXt", b"zTXt", b"eXIf", b"tIME", b"gAMA", b"iCCP"}
# Every chunk an evidence PNG may hold; anything else (private chunks included) is refused.
ALLOWED_CHUNKS = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"sRGB", b"sBIT", b"cHRM", b"bKGD", b"pHYs", b"cICP"}
# Bit depths per colour type, and channels per pixel.
BIT_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


class CheckError(Exception):
    """A problem that stops a check before it can look at the evidence (bad input, git or API failure)."""


def show(value: str) -> str:
    """Quotes an untrusted name for a message: control characters and non-ASCII are escaped."""
    return json.dumps(value)


@dataclasses.dataclass
class Report:
    """Errors, warnings and notices of one check, printed as GitHub annotations inside Actions."""

    errors: list[str] = dataclasses.field(default_factory=list)
    warnings: list[str] = dataclasses.field(default_factory=list)
    notices: list[str] = dataclasses.field(default_factory=list)

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def notice(self, message: str) -> None:
        self.notices.append(message)

    @property
    def ok(self) -> bool:
        return not self.errors

    def print(self, out=sys.stdout) -> None:
        actions = os.environ.get("GITHUB_ACTIONS") == "true"
        for level, messages in (("error", self.errors), ("warning", self.warnings), ("notice", self.notices)):
            for message in messages:
                if actions:
                    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
                    print(f"::{level}::{escaped}", file=out)
                else:
                    print(f"{level}: {message}", file=out)


# PNG


def check_png(data: bytes) -> list[str]:
    """Problems of one PNG: signature, chunk structure and CRCs, allowed chunks only, and pixel data that decodes."""
    if not data.startswith(PNG_SIGNATURE):
        return ["no PNG signature"]
    offset = len(PNG_SIGNATURE)
    header = None
    idat: list[bytes] = []
    seen: list[bytes] = []
    has_plte = False
    while True:
        if len(data) - offset < 12:
            return ["the file ends inside a chunk or before IEND"]
        length, kind = struct.unpack(">I4s", data[offset:offset + 8])
        end = offset + 12 + length
        if length > 2**31 - 1 or end > len(data):
            return ["a chunk runs past the end of the file"]
        if not all(65 <= c <= 90 or 97 <= c <= 122 for c in kind):
            return ["a chunk name is not four ASCII letters"]
        name = kind.decode("ascii")
        (crc,) = struct.unpack(">I", data[end - 4:end])
        if zlib.crc32(data[offset + 4:end - 4]) != crc:
            return [f"wrong CRC in {name}"]
        body = data[offset + 8:end - 4]
        if not seen and kind != b"IHDR":
            return ["the first chunk is not IHDR"]
        if kind in METADATA_CHUNKS:
            return [f"metadata chunk {name} (strip tEXt, iTXt, zTXt, eXIf, tIME, gAMA and iCCP)"]
        if kind not in ALLOWED_CHUNKS:
            return [f"chunk {name} is not allowed (allowed: {', '.join(sorted(c.decode() for c in ALLOWED_CHUNKS))})"]
        if kind in (b"IHDR", b"PLTE") and kind in seen:
            return [f"more than one {name}"]
        if kind == b"IDAT":
            if idat and seen[-1] != b"IDAT":
                return ["IDAT chunks are not consecutive"]
            idat.append(body)
        elif kind == b"IHDR":
            if length != 13:
                return ["IHDR has the wrong length"]
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            if idat:
                return ["PLTE after IDAT"]
            has_plte = True
        seen.append(kind)
        offset = end
        if kind == b"IEND":
            if length != 0:
                return ["IEND is not empty"]
            if offset != len(data):
                return ["data after IEND"]
            break
    if not idat:
        return ["no IDAT chunk"]
    width, height, depth, colour, compression, filtering, interlace = header
    if not (1 <= width <= 2**31 - 1 and 1 <= height <= 2**31 - 1):
        return ["width or height is zero or too large"]
    if colour not in BIT_DEPTHS or depth not in BIT_DEPTHS[colour]:
        return [f"invalid colour type {colour} with bit depth {depth}"]
    if compression != 0 or filtering != 0 or interlace not in (0, 1):
        return ["unknown compression, filter or interlace method"]
    if colour == 3 and not has_plte:
        return ["a palette image without PLTE"]
    if colour in (0, 4) and has_plte:
        return ["PLTE in a greyscale image"]
    return _check_pixels(b"".join(idat), width, height, depth, colour, interlace)


def _check_pixels(compressed: bytes, width: int, height: int, depth: int, colour: int, interlace: int) -> list[str]:
    """Decompresses the image data, bounded by its expected size, and checks every row's filter type."""
    bits = CHANNELS[colour] * depth
    passes = []
    if interlace:
        for x0, y0, dx, dy in ADAM7:
            pass_width = (width - x0 + dx - 1) // dx if width > x0 else 0
            pass_height = (height - y0 + dy - 1) // dy if height > y0 else 0
            if pass_width and pass_height:
                passes.append((pass_width, pass_height))
    else:
        passes.append((width, height))
    rows = [(1 + (w * bits + 7) // 8, h) for w, h in passes]
    expected = sum(row * h for row, h in rows)
    if expected > MAX_DECODED_BYTES:
        return [f"{width}x{height} px is too large to decode"]
    decompressor = zlib.decompressobj()
    try:
        # At most one byte more than expected: a larger stream is refused without inflating it.
        raw = decompressor.decompress(compressed, expected + 1)
    except zlib.error:
        return ["the image data does not decompress"]
    if len(raw) != expected or decompressor.unconsumed_tail or not decompressor.eof or decompressor.unused_data:
        return ["the image data does not match the size in IHDR"]
    offset = 0
    for row, h in rows:
        for _ in range(h):
            if raw[offset] > 4:
                return ["unknown row filter type"]
            offset += row
    return []


# WebP


def check_webp(data: bytes) -> list[str]:
    """Problems of one WebP: only the plain container of one still lossless image is allowed, a RIFF header and a single
    `VP8L` chunk. Metadata (EXIF, XMP, a colour profile), animation and lossy images need other chunks. The pixels are
    not decoded, because the standard library cannot: a broken bitstream, or bytes after its end inside the chunk, pass
    (README.md, "Image format")."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return ["no WebP signature"]
    if struct.unpack("<I", data[4:8])[0] != len(data) - 8:
        return ["the size in the RIFF header is not the size of the file"]
    kind = data[12:16]
    if kind != b"VP8L":
        return [f"the first chunk is {show(kind.decode('latin-1'))}, not VP8L: only a still lossless image without metadata "
                "is allowed"]
    if len(data) < 20:
        return ["the file ends inside a chunk"]
    (length,) = struct.unpack("<I", data[16:20])
    end = 20 + length + length % 2
    if end > len(data):
        return ["a chunk runs past the end of the file"]
    if end < len(data):
        return ["data after the VP8L chunk"]
    if length % 2 and data[-1] != 0:
        return ["the padding is not zero"]
    if length < 6 or data[20] != 0x2F:
        return ["no lossless image data"]
    # 14 bits each for width - 1 and height - 1, one for the use of alpha and three for the version.
    (bits,) = struct.unpack("<I", data[21:25])
    width, height, version = (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1, bits >> 29
    if version != 0:
        return [f"unknown version {version} of the lossless format"]
    if max(width, height) > MAX_SIDE_PX or 4 * width * height > MAX_DECODED_BYTES:
        return [f"{width}x{height} px is too large"]
    return []


# The check of each format, by the ending of the file name.
CHECKS = {"webp": check_webp, "png": check_png}


# Subfolder README.md


@dataclasses.dataclass(frozen=True)
class Subfolder:
    """One evidence subfolder `evidence/NNNNNN-<pr|issue>/YYYY-MM-DD_<run id>_<sha7>_<description>`."""

    top: str
    name: str
    number: int
    kind: str
    run_id: str
    sha7: str

    @property
    def path(self) -> str:
        return f"{EVIDENCE_ROOT}/{self.top}/{self.name}"


def parse_hashes(readme: str) -> tuple[dict[str, str], list[str]]:
    """The file table of a subfolder README.md (`| \\`<file>\\` | \\`<SHA-256>\\` |`) and its problems."""
    hashes: dict[str, str] = {}
    problems = []
    for line in readme.split("\n"):
        match = HASH_ROW.fullmatch(line.strip())
        if not match:
            continue
        name = match["name"]
        if not IMAGE.fullmatch(name):
            problems.append(f"the file table lists {show(name)}, which is not an image file name")
        elif name in hashes:
            problems.append(f"the file table lists {show(name)} twice")
        hashes[name] = match["sha256"]
    if not hashes:
        problems.append("no file table: one row | `<file>` | `<SHA-256>` | per rendered image")
    elif len(hashes) > MAX_IMAGES_PER_SUBFOLDER:
        problems.append(f"the file table lists {len(hashes)} images; at most {MAX_IMAGES_PER_SUBFOLDER} per run")
    return hashes, problems


def check_readme(data: bytes, sub: Subfolder, source: str, media: str) -> tuple[dict[str, str], list[str]]:
    """Problems of a subfolder README.md: text only, links only into the two repositories, the item, commit and run
    of its folder name, and the file table. Returns the table (file name to SHA-256) and the problems."""
    if len(data) > MAX_README_BYTES:
        return {}, [f"README.md is larger than {MAX_README_BYTES} bytes"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {}, ["README.md is not UTF-8"]
    if any((ord(c) < 32 and c != "\n") or ord(c) == 127 for c in text):
        return {}, ["README.md holds control characters (only line feeds are allowed)"]
    problems = []
    allowed = (f"https://github.com/{source}/", f"https://github.com/{media}/")
    urls = [url.rstrip(".,;:!?") for url in LINK.findall(text)]
    for url in urls:
        if not url.startswith(allowed):
            problems.append(f"README.md links outside {source} and {media}: {show(url)}")
    item = f"https://github.com/{source}/{'pull' if sub.kind == 'pr' else 'issues'}/{sub.number}"
    if not any(re.fullmatch(re.escape(item) + r"(?:[/#?].*)?", url) for url in urls):
        problems.append(f"README.md does not link {item}")
    commit_url = re.compile(re.escape(f"https://github.com/{source}/commit/") + "([0-9a-f]{40})")
    commits = {m[1] for url in urls if (m := commit_url.match(url))}
    if len(commits) != 1 or not next(iter(commits)).startswith(sub.sha7):
        problems.append(f"README.md must link exactly one commit https://github.com/{source}/commit/<sha>, starting "
                        f"with {sub.sha7} of the folder name")
    run = f"https://github.com/{media}/actions/runs/{sub.run_id}"
    if not any(re.fullmatch(re.escape(run) + r"(?:[/#?].*)?", url) for url in urls):
        problems.append(f"README.md does not link the run {run}")
    hashes, table_problems = parse_hashes(text)
    return hashes, problems + table_problems


# Artifacts


def artifact_hashes(path: pathlib.Path) -> dict[str, str]:
    """SHA-256 of every file of a run's artifact: the zip the REST API serves, or an extracted directory. The
    content is untrusted: only flat, regular files within the size limits are read."""
    hashes: dict[str, str] = {}
    if path.is_symlink():
        raise CheckError(f"artifact {show(str(path))} is a symbolic link")
    if path.is_dir():
        entries = sorted(path.iterdir())
        if len(entries) > MAX_ARTIFACT_FILES:
            raise CheckError(f"the artifact holds more than {MAX_ARTIFACT_FILES} files")
        for entry in entries:
            mode = entry.lstat().st_mode
            if not stat.S_ISREG(mode):
                raise CheckError(f"artifact entry {show(entry.name)} is not a regular file")
            if entry.stat().st_size > MAX_FILE_BYTES:
                raise CheckError(f"artifact file {show(entry.name)} is larger than {MAX_FILE_BYTES} bytes")
            hashes[entry.name] = hashlib.sha256(entry.read_bytes()).hexdigest()
        return hashes
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as error:
        raise CheckError(f"artifact {show(str(path))} is neither a directory nor a zip: {error}") from None
    with archive:
        members = archive.infolist()
        if len(members) > MAX_ARTIFACT_FILES:
            raise CheckError(f"the artifact holds more than {MAX_ARTIFACT_FILES} files")
        for member in members:
            name = member.filename
            unix_mode = member.external_attr >> 16
            special = stat.S_ISLNK(unix_mode) or stat.S_ISDIR(unix_mode)
            if member.is_dir() or "/" in name or "\\" in name or special:
                raise CheckError(f"artifact entry {show(name)} is not a flat regular file")
            if member.file_size > MAX_FILE_BYTES:
                raise CheckError(f"artifact file {show(name)} is larger than {MAX_FILE_BYTES} bytes")
            if name in hashes:
                raise CheckError(f"artifact file {show(name)} appears twice")
            digest = hashlib.sha256()
            try:
                with archive.open(member) as stream:
                    size = 0
                    while chunk := stream.read(65536):
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            raise CheckError(f"artifact file {show(name)} is larger than {MAX_FILE_BYTES} bytes")
                        digest.update(chunk)
            except (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError, NotImplementedError) as error:
                # Bad CRC, broken compressed data, encryption or an unknown compression method.
                raise CheckError(f"artifact file {show(name)} cannot be read: {error}") from None
            hashes[name] = digest.hexdigest()
    return hashes


def parse_artifacts(values: Iterable[str]) -> dict[str, pathlib.Path]:
    """`RUN_ID=PATH` options to a map from run id to artifact path."""
    artifacts = {}
    for value in values:
        run_id, sep, path = value.partition("=")
        if not sep or not re.fullmatch(r"[1-9][0-9]{0,19}", run_id) or not path:
            raise CheckError(f"--artifact {show(value)}: expected RUN_ID=PATH")
        artifacts[run_id] = pathlib.Path(path)
    return artifacts


# GitHub REST API


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def run_problems(run: dict, media: str, workflow: str, events: tuple[str, ...]) -> list[str]:
    """Why `run` is not a run of `workflow` of `media` itself, started with one of `events` on `main`. That its commit
    is on the history of `main` is for the caller to check: a run started from a tag named main also says `main`."""
    problems = []
    if (run.get("repository") or {}).get("full_name") != media:
        problems.append(f"it belongs to another repository than {media}")
    if (run.get("head_repository") or {}).get("full_name") != media:
        problems.append("its workflow comes from a fork")
    if str(run.get("path", "")).split("@")[0] != workflow:
        problems.append(f"it is not a run of {workflow}")
    if run.get("event") not in events or run.get("head_branch") != "main":
        problems.append(f"it was not started with {' or '.join(events)} on main")
    if not FULL_SHA.fullmatch(str(run.get("head_sha", ""))):
        problems.append("it has no commit")
    return problems


class GitHub:
    """The REST calls the checks make, all reads. Redirects are not followed: a transferred issue is refused, and an
    artifact's download address is fetched without the token."""

    # Schemes an artifact download may be redirected to.
    download_schemes: tuple[str, ...] = ("https",)

    def __init__(self, token: str | None = None, api_url: str = API_URL) -> None:
        self.token = token
        self.api_url = api_url
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _request(self, method: str, path: str, body: dict | None = None) -> urllib.request.Request:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(f"{self.api_url}/{path}", data=data, method=method)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "saltboard-qa-media-checks")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        return request

    def send(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        """One REST call: the HTTP status and the JSON answer (empty for an error or an empty answer)."""
        try:
            with self.opener.open(self._request(method, path, body), timeout=60) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as error:
            return error.code, {}
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise CheckError(f"{method} {path} failed: {error}") from None

    def get(self, path: str) -> tuple[int, dict]:
        return self.send("GET", path)

    def item_kind(self, repository: str, number: int) -> str | None:
        """`pr` or `issue` for a number of `repository`, or None when it does not exist."""
        status, item = self.get(f"repos/{repository}/issues/{number}")
        if status in (404, 410):
            return None
        if status in (301, 302, 307, 308):
            raise CheckError(f"{repository}#{number} was transferred to another repository; it cannot hold evidence")
        if status != 200 or item.get("number") != number:
            raise CheckError(f"GET repos/{repository}/issues/{number} answered HTTP {status}")
        if not str(item.get("html_url", "")).startswith(f"https://github.com/{repository}/"):
            raise CheckError(f"{repository}#{number} belongs to another repository")
        return "pr" if "pull_request" in item else "issue"

    def repository_size_kib(self, repository: str) -> int:
        status, repo = self.get(f"repos/{repository}")
        if status != 200 or not isinstance(repo.get("size"), int):
            raise CheckError(f"GET repos/{repository} answered HTTP {status} without a size")
        return repo["size"]

    def pull(self, repository: str, number: int) -> dict:
        status, pull = self.get(f"repos/{repository}/pulls/{number}")
        if status != 200:
            raise CheckError(f"GET repos/{repository}/pulls/{number} answered HTTP {status}")
        return pull

    def publish_run(self, media: str, run_id: str) -> dict:
        """The run `run_id` of `media`, which must be a run of the Publish evidence workflow started with
        `workflow_dispatch` on `main` of `media` itself: only such a run renders evidence."""
        status, run = self.get(f"repos/{media}/actions/runs/{run_id}")
        if status != 200 or run.get("id") != int(run_id):
            raise CheckError(f"run {run_id} is not a run of {media} (HTTP {status})")
        problems = run_problems(run, media, PUBLISH_WORKFLOW, ("workflow_dispatch",))
        if problems:
            raise CheckError(f"run {run_id} cannot hold evidence: {'; '.join(problems)}")
        return run

    def run_artifact(self, media: str, run_id: str) -> dict:
        """The one artifact `qa-screenshots-<run id>` of the run, unexpired and within MAX_ARTIFACT_BYTES."""
        name = f"{ARTIFACT_PREFIX}{run_id}"
        status, answer = self.get(f"repos/{media}/actions/runs/{run_id}/artifacts?name={name}&per_page=100")
        if status != 200:
            raise CheckError(f"the artifacts of run {run_id} cannot be listed (HTTP {status})")
        artifacts = [a for a in answer.get("artifacts") or [] if a.get("name") == name]
        if len(artifacts) != 1:
            raise CheckError(f"run {run_id} has {len(artifacts)} artifacts named {name}; expected exactly one")
        artifact = artifacts[0]
        if artifact.get("expired"):
            raise CheckError(f"the artifact {name} has expired; start a new Publish evidence run")
        if (artifact.get("workflow_run") or {}).get("id") != int(run_id):
            raise CheckError(f"the artifact {name} belongs to another run")
        size = artifact.get("size_in_bytes")
        if not isinstance(size, int) or not isinstance(artifact.get("id"), int) or size > MAX_ARTIFACT_BYTES:
            raise CheckError(f"the artifact {name} is larger than {MAX_ARTIFACT_BYTES} bytes or has no size")
        return artifact

    def download_artifact(self, media: str, artifact: dict, destination: pathlib.Path) -> pathlib.Path:
        """Saves an artifact's zip to `destination`. The API answers with a redirect to a signed address, which is
        fetched without the token; the download stops beyond MAX_ARTIFACT_BYTES."""
        path = f"repos/{media}/actions/artifacts/{artifact['id']}/zip"
        try:
            with self.opener.open(self._request("GET", path), timeout=60) as response:
                raise CheckError(f"GET {path} answered HTTP {response.status} instead of a redirect")
        except urllib.error.HTTPError as error:
            location = error.headers.get("Location", "") if error.code in (302, 303, 307) else ""
            if not location:
                raise CheckError(f"GET {path} answered HTTP {error.code} without a download address") from None
        except (urllib.error.URLError, TimeoutError) as error:
            raise CheckError(f"GET {path} failed: {error}") from None
        if urllib.parse.urlsplit(location).scheme not in self.download_schemes:
            raise CheckError(f"the download address of artifact {artifact['id']} is not HTTPS")
        request = urllib.request.Request(location, headers={"User-Agent": "saltboard-qa-media-checks"})
        size = 0
        try:
            with urllib.request.urlopen(request, timeout=120) as response, destination.open("wb") as out:
                while chunk := response.read(65536):
                    size += len(chunk)
                    if size > MAX_ARTIFACT_BYTES:
                        raise CheckError(f"artifact {artifact['id']} is larger than {MAX_ARTIFACT_BYTES} bytes")
                    out.write(chunk)
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise CheckError(f"artifact {artifact['id']} cannot be downloaded: {error}") from None
        return destination


# Evidence


@dataclasses.dataclass
class AddedFile:
    """A file an evidence PR adds: its path, size, whether it is a plain file (git mode 100644 or a regular file on
    disk) and a reader for its bytes (called only when the size is within the limits)."""

    path: str
    size: int
    regular: bool
    read: Callable[[], bytes]


def is_evidence_path(path: str) -> bool:
    """Evidence lives below the top-level folder `evidence/`, and nothing else does."""
    return path == EVIDENCE_ROOT or path.startswith(f"{EVIDENCE_ROOT}/")


def _subfolder(top: str, name: str) -> Subfolder | None:
    top_match = NUMBER_FOLDER.fullmatch(top)
    sub_match = SUBFOLDER.fullmatch(name)
    if not top_match or not sub_match or int(top_match["number"]) == 0:
        return None
    return Subfolder(top, name, int(top_match["number"]), top_match["kind"], sub_match["run_id"], sub_match["sha7"])


def evidence_subfolder(path: str) -> Subfolder | None:
    """The subfolder of an evidence file `evidence/NNNNNN-<pr|issue>/<subfolder>/<file>` with valid folder names."""
    parts = path.split("/")
    if len(parts) != 4 or parts[0] != EVIDENCE_ROOT:
        return None
    return _subfolder(parts[1], parts[2])


def check_evidence(
    added: list[AddedFile],
    base_paths: set[str],
    github: GitHub,
    source: str,
    media: str,
    artifacts: dict[str, pathlib.Path] | None = None,
    require_artifacts: bool = False,
    today: datetime.date | None = None,
) -> Report:
    """Validates added evidence against the paths already on `main`: structure, names, images, limits, provenance,
    the type of each number in the source repository and the repository size budget."""
    report = Report()
    artifacts = artifacts or {}
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    if not added:
        report.error("no evidence files")
        return report

    # Structure and names.
    by_subfolder: dict[str, list[AddedFile]] = {}
    subfolders: dict[str, Subfolder] = {}
    for file in added:
        parts = file.path.split("/")
        if len(parts) != 4 or parts[0] != EVIDENCE_ROOT:
            report.error(f"{show(file.path)}: evidence files live in {EVIDENCE_ROOT}/NNNNNN-<pr|issue>/<subfolder>/"
                         "<file>")
            continue
        _, top, name, _ = parts
        if not NUMBER_FOLDER.fullmatch(top) or top.startswith("000000"):
            report.error(f"{show(top)}: folders in {EVIDENCE_ROOT}/ are NNNNNN-pr or NNNNNN-issue (6 digits, 000001 to "
                         "999999)")
            continue
        sub = _subfolder(top, name)
        if sub is None:
            report.error(f"{show(top + '/' + name)}: subfolders are YYYY-MM-DD_<run id>_<sha7>_<description>")
            continue
        subfolders[sub.path] = sub
        by_subfolder.setdefault(sub.path, []).append(file)
    if not report.ok:
        return report

    for path, sub in subfolders.items():
        match = SUBFOLDER.fullmatch(sub.name)
        try:
            date = datetime.date.fromisoformat(match["date"])
        except ValueError:
            report.error(f"{show(path)}: {match['date']} is not a date")
        else:
            if date > today:
                report.error(f"{show(path)}: the date {date} is in the future")
        if len(match["description"]) > MAX_DESCRIPTION_LENGTH:
            report.error(f"{show(path)}: the description is longer than {MAX_DESCRIPTION_LENGTH} characters")

    # New subfolders only; one number folder per number; one subfolder per run id.
    base_evidence = [p.split("/") for p in base_paths if is_evidence_path(p)]
    base_subfolders = {"/".join(parts[:3]) for parts in base_evidence if len(parts) >= 4}
    kinds: dict[str, set[str]] = {}
    runs: dict[str, set[str]] = {}
    for path in base_subfolders:
        _, top, name = path.split("/")
        if (sub := _subfolder(top, name)) is not None:
            kinds.setdefault(sub.top[:6], set()).add(sub.kind)
            runs.setdefault(sub.run_id, set()).add(path)
    for top in {parts[1] for parts in base_evidence if len(parts) >= 3}:
        if (match := NUMBER_FOLDER.fullmatch(top)) is not None:
            kinds.setdefault(match["number"], set()).add(match["kind"])
    for path, sub in subfolders.items():
        if path in base_subfolders:
            report.error(f"{show(path)} is already on main: evidence is added in new subfolders only")
        kinds.setdefault(sub.top[:6], set()).add(sub.kind)
        runs.setdefault(sub.run_id, set()).add(path)
    for number, number_kinds in sorted(kinds.items()):
        if len(number_kinds) > 1:
            report.error(f"{number}: both {number}-pr and {number}-issue; one number folder per number")
    for run_id, paths in sorted(runs.items()):
        if len(paths) > 1:
            report.error(f"run {run_id} has more than one subfolder: {', '.join(sorted(paths))}")

    # Files, limits, images and provenance per subfolder.
    total = sum(file.size for file in added)
    if total > MAX_PR_BYTES:
        report.error(f"the evidence adds {total} bytes; at most {MAX_PR_BYTES} per pull request")
    for path, files in sorted(by_subfolder.items()):
        _check_subfolder(report, subfolders[path], files, source, media, artifacts, require_artifacts)

    # The source repository: each number exists with the type of its folder.
    for number in sorted({sub.number for sub in subfolders.values()}):
        expected = next(sub.kind for sub in subfolders.values() if sub.number == number)
        try:
            kind = github.item_kind(source, number)
        except CheckError as error:
            report.error(str(error))
            continue
        if kind is None:
            report.error(f"{source}#{number} does not exist")
        elif kind != expected:
            report.error(f"{source}#{number} is {'a pull request' if kind == 'pr' else 'an issue'}: its folder is "
                         f"{number:06d}-{kind}")

    # The repository size budget.
    try:
        size = github.repository_size_kib(media)
    except CheckError as error:
        report.error(str(error))
    else:
        mib = size // 1024
        if size >= BUDGET_FAIL_KIB:
            report.error(f"{media} is {mib} MiB, at or over the budget of {BUDGET_FAIL_KIB // 1024} MiB: new evidence "
                         "goes to a new media repository (README.md, \"Size budget\")")
        elif size >= BUDGET_WARN_KIB:
            report.warning(f"{media} is {mib} MiB; new evidence is refused from {BUDGET_FAIL_KIB // 1024} MiB")
    return report


def _check_subfolder(
    report: Report,
    sub: Subfolder,
    files: list[AddedFile],
    source: str,
    media: str,
    artifacts: dict[str, pathlib.Path],
    require_artifacts: bool,
) -> None:
    images: dict[str, AddedFile] = {}
    readme = None
    for file in files:
        name = file.path.rsplit("/", 1)[1]
        if not file.regular:
            report.error(f"{show(file.path)} is not a plain file (symbolic link, submodule or executable)")
        elif file.size > MAX_FILE_BYTES:
            report.error(f"{show(file.path)} has {file.size} bytes; at most {MAX_FILE_BYTES} per file")
        elif name == README:
            readme = file
        elif IMAGE.fullmatch(name):
            images[name] = file
        else:
            report.error(f"{show(file.path)}: only {README} and images named {IMAGE_GRAMMAR}")
    if readme is None:
        report.error(f"{show(sub.path)} has no {README}")
    if not images:
        report.error(f"{show(sub.path)} has no images")
    if len(images) > MAX_IMAGES_PER_SUBFOLDER:
        report.error(f"{show(sub.path)} has {len(images)} images; at most {MAX_IMAGES_PER_SUBFOLDER} per run")

    # The screen, data set and state of each set; a run of one set has no set in its names (None).
    sets: dict[str | None, set[tuple[str, ...]]] = {}
    for name, file in sorted(images.items()):
        match = IMAGE.fullmatch(name)
        sets.setdefault(match["set"], set()).add((match["screen"], match["data_set"], match["state"]))
        if int(match["font"]) not in FONT_PERCENT:
            report.error(f"{show(file.path)}: font scale fs{match['font']} is outside fs85 to fs200")
        if int(match["width"]) not in WINDOW_DP or int(match["height"]) not in WINDOW_DP:
            report.error(f"{show(file.path)}: window {match['width']}x{match['height']} dp is outside 240 to 2400")
    if None in sets and len(sets) > 1:
        report.error(f"{show(sub.path)}: either every image names its set (set<n>_) or none does")
    for number, kinds in sets.items():
        if len(kinds) > 1:
            report.error(f"{show(sub.path)}: {f'set {number}' if number else 'a run without sets'} has one screen, "
                         f"data set and state; the images mix {len(kinds)}")

    hashes: dict[str, str] = {}
    if readme is not None and readme.regular and readme.size <= MAX_FILE_BYTES:
        hashes, problems = check_readme(readme.read(), sub, source, media)
        for problem in problems:
            report.error(f"{show(sub.path)}: {problem}")

    for name, file in sorted(images.items()):
        if not file.regular or file.size > MAX_FILE_BYTES:
            continue
        data = file.read()
        for problem in CHECKS[IMAGE.fullmatch(name)["format"]](data):
            report.error(f"{show(file.path)}: {problem}")
        if readme is None:
            continue
        if name not in hashes:
            report.error(f"{show(file.path)} is not in the file table of {README}: only rendered images are added")
        elif hashlib.sha256(data).hexdigest() != hashes[name]:
            report.error(f"{show(file.path)} does not match its SHA-256 in {README}")

    artifact = artifacts.get(sub.run_id)
    if artifact is None:
        if require_artifacts:
            report.error(f"{show(sub.path)}: no artifact of run {sub.run_id} to compare the file table with")
        else:
            report.notice(f"{show(sub.path)}: the file table is not compared with the artifact of run {sub.run_id}")
        return
    try:
        rendered = artifact_hashes(artifact)
    except CheckError as error:
        report.error(f"{show(sub.path)}: {error}")
        return
    if rendered != hashes:
        missing = sorted(set(rendered) - set(hashes))
        extra = sorted(set(hashes) - set(rendered))
        changed = sorted(n for n in set(rendered) & set(hashes) if rendered[n] != hashes[n])
        report.error(f"{show(sub.path)}: the file table of {README} differs from the artifact of run {sub.run_id} "
                     f"(not listed: {len(missing)}, not rendered: {len(extra)}, other hash: {len(changed)})")


# Pull requests


@dataclasses.dataclass(frozen=True)
class Change:
    """One changed path of a pull request, from `git diff --raw`: status A, D, M or T and the new mode and blob."""

    status: str
    path: str
    mode: str
    blob: str


@dataclasses.dataclass
class Classification:
    """The kind of a pull request: `evidence`, `repository` or `mixed`, with the changes behind it."""

    kind: str
    additions: list[Change]
    removals: list[Change]
    others: list[Change]
    modified_evidence: list[Change]


def classify(changes: list[Change]) -> Classification:
    """Evidence PRs only add evidence files; repository PRs change anything else, which includes deleting evidence
    already on main (the removal procedure). A PR with both is `mixed`. Evidence on main is never changed in
    place."""
    additions = [c for c in changes if is_evidence_path(c.path) and c.status == "A"]
    removals = [c for c in changes if is_evidence_path(c.path) and c.status == "D"]
    modified = [c for c in changes if is_evidence_path(c.path) and c.status not in ("A", "D")]
    others = [c for c in changes if not is_evidence_path(c.path)]
    if additions and (removals or others or modified):
        kind = "mixed"
    elif additions:
        kind = "evidence"
    else:
        kind = "repository"
    return Classification(kind, additions, removals, others, modified)


def git(repo: pathlib.Path, *args: str) -> bytes:
    try:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout
    except subprocess.CalledProcessError as error:
        message = error.stderr.decode("utf-8", "replace").strip()
        raise CheckError(f"git {' '.join(args[:2])} failed: {message}") from None


def has_commit(repo: pathlib.Path, rev: str) -> bool:
    """Whether `repo` holds the commit `rev`."""
    result = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", "--end-of-options", f"{rev}^{{commit}}"],
                            capture_output=True, check=False)
    return result.returncode == 0


def ensure_commits(repo: pathlib.Path, *revs: str) -> None:
    """Fetches the commits `revs` (full SHAs) that `repo` lacks from its remote `origin`, by SHA, with their
    history. The checkout of a pull request holds its head only while the pull request is open; after the merge its
    branch is gone, and GitHub keeps the head reachable under `refs/pull/<n>/head`. Comparing the same commits gives
    a pull request the same result before and after its merge. A commit that cannot be fetched stops the check."""
    for rev in revs:
        if not FULL_SHA.fullmatch(rev):
            raise CheckError(f"{show(rev)} is not a full commit SHA")
    missing = [rev for rev in dict.fromkeys(revs) if not has_commit(repo, rev)]
    if not missing:
        return
    git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", "--quiet", "origin", *missing)
    for rev in missing:
        if not has_commit(repo, rev):
            raise CheckError(f"the commit {rev} cannot be fetched from origin")


def changed_paths(repo: pathlib.Path, base: str, head: str) -> list[Change]:
    """The changes from the merge base of `base` and `head` to `head`, without rename detection. Commits that `repo`
    lacks are fetched first (ensure_commits)."""
    ensure_commits(repo, base, head)
    return parse_raw_diff(git(repo, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--no-ext-diff",
                              f"{base}...{head}", "--"))


def parse_raw_diff(out: bytes) -> list[Change]:
    """Parses `git diff --raw -z` output: `:<old mode> <new mode> <old blob> <new blob> <status>` NUL `<path>` NUL."""
    fields = out.split(b"\0")
    changes = []
    i = 0
    while i + 1 < len(fields) and fields[i]:
        _, new_mode, _, new_blob, status = fields[i].decode("ascii").lstrip(":").split(" ")
        path = fields[i + 1].decode("utf-8", "surrogateescape")
        changes.append(Change(status[:1], path, new_mode, new_blob))
        i += 2
    return changes


def tree_paths(repo: pathlib.Path, rev: str) -> set[str]:
    out = git(repo, "ls-tree", "-r", "-z", "--name-only", rev)
    return {p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p}


def check_pull_request(
    repo: pathlib.Path,
    base: str,
    head: str,
    github: GitHub,
    source: str,
    media: str,
    artifacts: dict[str, pathlib.Path] | None = None,
    require_artifacts: bool = False,
    today: datetime.date | None = None,
) -> Report:
    """The required structure check: classifies the pull request and validates the evidence of an evidence PR."""
    for rev in (base, head):
        if not FULL_SHA.fullmatch(rev):
            raise CheckError(f"{show(rev)} is not a full commit SHA")
    changes = changed_paths(repo, base, head)
    result = classify(changes)
    if result.modified_evidence:
        report = Report()
        for change in result.modified_evidence:
            report.error(f"{show(change.path)} is changed in place; evidence on main is never changed (AGENTS.md, "
                         "\"Removing evidence\")")
        return report
    if result.kind == "mixed":
        report = Report()
        report.error(f"this pull request adds evidence ({len(result.additions)} files) and changes other files "
                     f"({len(changes) - len(result.additions)}); evidence PRs and repository PRs are separate")
        return report
    if result.kind == "repository":
        report = Report()
        report.notice(f"Repository PR: {len(result.others)} repository file(s) changed; evidence is not validated.")
        if result.removals:
            report.notice(f"It deletes {len(result.removals)} evidence file(s) from main (removal procedure); a "
                          "maintainer reviews and merges it.")
        return report

    def reader(blob: str) -> Callable[[], bytes]:
        return lambda: git(repo, "cat-file", "blob", blob)

    added = []
    for change in result.additions:
        size = int(git(repo, "cat-file", "-s", change.blob).strip()) if change.mode != "160000" else 0
        added.append(AddedFile(change.path, size, change.mode == "100644", reader(change.blob)))
    report = check_evidence(added, tree_paths(repo, base), github, source, media, artifacts, require_artifacts, today)
    if report.ok:
        report.notice(f"Evidence PR: {len(added)} file(s) valid.")
    return report


def is_ancestor(repo: pathlib.Path, commit: str, rev: str) -> bool:
    """Whether `commit` is `rev` or one of its ancestors; False when `repo` does not have it."""
    result = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", "--end-of-options", commit, rev],
                            capture_output=True, check=False)
    return result.returncode == 0


def fetch_artifacts(
    repo: pathlib.Path, base: str, head: str, github: GitHub, media: str, directory: pathlib.Path
) -> dict[str, pathlib.Path]:
    """The artifacts of the runs named by the subfolders an evidence PR adds, downloaded into `directory`: one per run
    id, each from a run of the Publish evidence workflow of `media` (GitHub.publish_run) whose commit is on the history
    of `base`, the pull request's base on `main`. A run reports `head_branch` main also when it was started from a tag
    named main, whose workflow could make any artifact; the commit tells them apart. Other pull requests have none;
    names that do not follow the formats are left to the check."""
    for rev in (base, head):
        if not FULL_SHA.fullmatch(rev):
            raise CheckError(f"{show(rev)} is not a full commit SHA")
    result = classify(changed_paths(repo, base, head))
    if result.kind != "evidence" or result.modified_evidence:
        return {}
    run_ids = {sub.run_id for change in result.additions if (sub := evidence_subfolder(change.path)) is not None}
    found = {}
    for run_id in sorted(run_ids):
        commit = github.publish_run(media, run_id)["head_sha"]
        if not is_ancestor(repo, commit, base):
            raise CheckError(f"run {run_id} cannot hold evidence: its commit {commit} is not on main (the history of "
                             f"{base})")
        artifact = github.run_artifact(media, run_id)
        directory.mkdir(parents=True, exist_ok=True)
        found[run_id] = github.download_artifact(media, artifact, directory / f"{run_id}.zip")
    return found


def check_directory(
    root: pathlib.Path,
    base_paths: set[str],
    github: GitHub,
    source: str,
    media: str,
    artifacts: dict[str, pathlib.Path] | None = None,
    require_artifacts: bool = False,
    today: datetime.date | None = None,
) -> Report:
    """Validates every file below `root` (laid out like the repository) as new evidence, before it is pushed."""
    added = []
    report = Report()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not is_evidence_path(relative):
            report.error(f"{show(relative)} is outside {EVIDENCE_ROOT}/")
            continue
        added.append(AddedFile(relative, path.lstat().st_size, stat.S_ISREG(mode), path.read_bytes))
    if not report.ok:
        return report
    report = check_evidence(added, base_paths, github, source, media, artifacts, require_artifacts, today)
    if report.ok:
        report.notice(f"{len(added)} evidence file(s) valid.")
    return report


def base_paths_from_tree(path: pathlib.Path) -> set[str]:
    """The blob paths of a `GET /repos/{repo}/git/trees/<ref>?recursive=1` answer; a truncated tree is refused."""
    tree = json.loads(path.read_text(encoding="utf-8"))
    if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise CheckError(f"{show(str(path))} is not a complete recursive git tree")
    return {entry["path"] for entry in tree["tree"] if entry.get("type") == "blob"}


def pull_info(event_name: str, event_path: pathlib.Path) -> dict:
    """The number, title, base and head of the pull request a `pull_request` check run is for, from its event."""
    if event_name != "pull_request":
        raise CheckError(f"unsupported event {show(event_name)}; the checks run on pull_request only")
    pull = json.loads(event_path.read_text(encoding="utf-8"))["pull_request"]
    info = {"number": pull["number"], "title": pull["title"], "base": pull["base"]["sha"], "head": pull["head"]["sha"]}
    for key in ("base", "head"):
        if not FULL_SHA.fullmatch(str(info[key])):
            raise CheckError(f"the pull request's {key} is not a full commit SHA")
    return info


# Workflows: no Actions cache


_COMMENT = re.compile(r"(^|\s)#.*$")
_KEY = re.compile(r"^(\s*)(?:-\s+)?([A-Za-z0-9_-]+)\s*:\s*(.*)$")


def _strip_comment(line: str) -> str:
    return _COMMENT.sub("", line).rstrip()


def check_no_cache(text: str) -> list[str]:
    """Problems of one workflow or action file: `actions/cache`, a `cache` input other than `false`, a
    `setup-gradle` step without `cache-disabled: true`, `setup-go` without `cache: false` and `setup-node` without
    `package-manager-cache: false` (both cache by default)."""
    lines = [_strip_comment(line) for line in text.split("\n")]
    problems = []
    for number, line in enumerate(lines, 1):
        if re.search(r"\bactions/cache\b", line):
            problems.append(f"line {number}: actions/cache")
        for match in re.finditer(r"(?:^|[\s{,])cache\s*:\s*([^,}\s]*)", line):
            value = match[1].strip("'\"")
            if value != "false":
                problems.append(f"line {number}: cache: {value or '(block)'}")
    for number, line in enumerate(lines, 1):
        uses = re.search(r"\buses\s*:\s*['\"]?([^@'\"\s]+)", line)
        if not uses:
            continue
        action = uses[1]
        step = _step_lines(lines, number - 1)
        inputs = {}
        for step_line in step:
            for key, value in re.findall(r"(?:^|[\s{,])([A-Za-z0-9_-]+)\s*:\s*([^,}\s]*)", step_line):
                inputs[key] = value.strip("'\"")
        if action.startswith("gradle/actions/setup-gradle") and inputs.get("cache-disabled") != "true":
            problems.append(f"line {number}: setup-gradle without cache-disabled: true")
        if action == "actions/setup-go" and inputs.get("cache") != "false":
            problems.append(f"line {number}: setup-go without cache: false")
        if action == "actions/setup-node" and inputs.get("package-manager-cache") != "false":
            problems.append(f"line {number}: setup-node without package-manager-cache: false")
    return problems


def _step_lines(lines: list[str], index: int) -> list[str]:
    """The lines of the step whose `uses:` key is on line `index`: the keys at its column and everything deeper."""
    match = _KEY.match(lines[index])
    column = lines[index].index(match[2]) if match else 0
    step = [lines[index]]
    if not re.match(r"^\s*-\s", lines[index]):
        # `uses` is not the step's first key: the keys before it, up to the line with the step's dash.
        i = index - 1
        while i >= 0 and lines[i].strip() and _indent(lines[i]) >= column:
            step.insert(0, lines[i])
            i -= 1
        if i >= 0 and re.match(r"^\s*-\s", lines[i]) and _indent(lines[i]) == column - 2:
            step.insert(0, lines[i])
    i = index + 1
    while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) >= column):
        step.append(lines[i])
        i += 1
    return step


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def workflow_files(root: pathlib.Path) -> list[pathlib.Path]:
    """Every workflow (`.github/workflows/*.yml`) and every local action (`action.yml` anywhere outside `.git` and
    `evidence/`, which holds only images and README.md files)."""
    workflows = root / ".github" / "workflows"
    files = set()
    if workflows.is_dir():
        files.update(p for p in workflows.iterdir() if p.suffix in (".yml", ".yaml") and p.is_file())
    for directory, subdirectories, names in os.walk(root):
        here = pathlib.Path(directory)
        if here == root:
            subdirectories[:] = [d for d in subdirectories if d not in (".git", EVIDENCE_ROOT)]
        files.update(here / name for name in names if name in ("action.yml", "action.yaml"))
    return sorted(files)


def check_workflows(root: pathlib.Path) -> Report:
    """The "No Actions cache" guard over every workflow and action of the repository."""
    report = Report()
    files = workflow_files(root)
    for path in files:
        for problem in check_no_cache(path.read_text(encoding="utf-8")):
            report.error(f"{path.relative_to(root).as_posix()}: {problem}; no Actions cache in any workflow "
                         "(AGENTS.md, \"Security\")")
    if report.ok:
        report.notice(f"No Actions cache in {len(files)} workflow and action file(s).")
    return report


# Command line


def _repositories() -> tuple[str, str]:
    source = os.environ.get("SOURCE_REPOSITORY", "")
    media = os.environ.get("MEDIA_REPOSITORY", "")
    for name, value in (("SOURCE_REPOSITORY", source), ("MEDIA_REPOSITORY", media)):
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", value):
            raise CheckError(f"set {name} to owner/repository")
    return source, media


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    info = commands.add_parser("pull-info", help="write the pull request of this check run as JSON")
    info.add_argument("--output", required=True, type=pathlib.Path)
    info.add_argument("--repo", default=".", type=pathlib.Path)
    for name in ("pull-request", "directory"):
        command = commands.add_parser(name)
        if name == "pull-request":
            command.add_argument("--base", required=True)
            command.add_argument("--head", required=True)
            command.add_argument("--repo", default=".", type=pathlib.Path)
        else:
            command.add_argument("--root", required=True, type=pathlib.Path)
            command.add_argument("--base-tree-json", type=pathlib.Path)
        command.add_argument("--artifact", action="append", default=[], metavar="RUN_ID=PATH")
        command.add_argument("--require-artifacts", action="store_true")
    fetch = commands.add_parser("artifacts", help="download the run artifacts of the evidence a pull request adds")
    fetch.add_argument("--base", required=True)
    fetch.add_argument("--head", required=True)
    fetch.add_argument("--repo", default=".", type=pathlib.Path)
    fetch.add_argument("--directory", required=True, type=pathlib.Path)
    fetch.add_argument("--output", required=True, type=pathlib.Path)
    workflows = commands.add_parser("workflows", help="fail on any Actions cache in the repository's workflows")
    workflows.add_argument("--root", default=".", type=pathlib.Path)
    args = parser.parse_args(argv)

    try:
        if args.command == "workflows":
            report = check_workflows(args.root)
        else:
            source, media = _repositories()
            github = GitHub(os.environ.get("GITHUB_TOKEN") or None)
            if args.command == "pull-info":
                result = pull_info(os.environ.get("GITHUB_EVENT_NAME", ""),
                                   pathlib.Path(os.environ.get("GITHUB_EVENT_PATH", "")))
                ensure_commits(args.repo, result["base"], result["head"])
                args.output.write_text(json.dumps(result), encoding="utf-8")
                print(f"Pull request #{result['number']}: base {result['base']}, head {result['head']}.")
                return 0
            if args.command == "artifacts":
                found = fetch_artifacts(args.repo, args.base, args.head, github, media, args.directory)
                args.output.write_text("".join(f"{run_id}={path}\n" for run_id, path in found.items()),
                                       encoding="utf-8")
                print(f"{len(found)} run artifact(s) downloaded.")
                return 0
            artifacts = parse_artifacts(args.artifact)
            if args.command == "pull-request":
                report = check_pull_request(args.repo, args.base, args.head, github, source, media, artifacts,
                                            args.require_artifacts)
            else:
                base = base_paths_from_tree(args.base_tree_json) if args.base_tree_json else set()
                report = check_directory(args.root, base, github, source, media, artifacts, args.require_artifacts)
    except CheckError as error:
        Report(errors=[str(error)]).print()
        return 1
    report.print()
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
