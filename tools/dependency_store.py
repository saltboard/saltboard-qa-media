# SPDX-FileCopyrightText: 2026 Bartłomiej Krukowski and the Saltboard contributors
# SPDX-License-Identifier: Apache-2.0

"""The dependency store of the renders (README.md, "Dependency store"): the Gradle dependencies that a run of
`.github/workflows/dependency-store.yml` downloaded, kept as an artifact of that run. Python standard library only;
it reads the REST API, downloads no artifact and runs no code of the source repository. Commands:

- `find`: the store for the render of the commit `SHA`, as `dependency_store=<artifact id>@sha256:<digest>` in
  `GITHUB_OUTPUT`: the one made for the commit's dependency checksums, else the newest one, which holds most of the
  same files. Only artifacts of trusted runs count (`stores`). Without one, or when anything goes wrong, the output is
  `none` and the render downloads everything itself: the store never fails a render.
- `plan`: for the store workflow, the commit on `main` of the source repository to store the dependencies of (`sha`)
  and whether a new store is needed (`needed`): always in a run started by hand, for example after a change to what a
  render downloads, which the checksums do not show.

The repositories come from `SOURCE_REPOSITORY` and `MEDIA_REPOSITORY`, the token from `GITHUB_TOKEN`.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import dataclasses
import datetime
import hashlib
import os
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import check_evidence as ce  # this directory is on the path only from here on

STORE_WORKFLOW = ".github/workflows/dependency-store.yml"
EVENTS = ("schedule", "workflow_dispatch")
# Files of the source repository: the checksums of its dependencies and the render workflow, which pins Gradle.
CHECKSUMS = "android/gradle/verification-metadata.xml"
RENDER_WORKFLOW = ".github/workflows/qa-render.yml"
GRADLE_VERSION = re.compile(r'^  GRADLE_VERSION: "([0-9]+(?:\.[0-9]+){1,2})"$', re.MULTILINE)
# `dependencies-<Gradle version>-<SHA-256 of the checksum file>`, named by the render workflow.
ARTIFACT = re.compile(r"dependencies-[0-9]+(?:\.[0-9]+){1,2}-(?P<checksums>[0-9a-f]{64})")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# The render workflow refuses a larger store.
MAX_STORE_BYTES = 3 * 1024**3
# How many successful store runs are looked at: about twice as many as start by schedule while a store is kept.
MAX_RUNS = 20
# A store that expires sooner than this is made again, so that there is always one.
RENEW_BEFORE = datetime.timedelta(days=7)


@dataclasses.dataclass(frozen=True)
class Store:
    """The artifact of a trusted store run."""

    artifact_id: int
    digest: str
    name: str
    expires: datetime.datetime

    @property
    def reference(self) -> str:
        """What the render workflow takes as `dependency_store`."""
        return f"{self.artifact_id}@{self.digest}"


def _get(github: ce.GitHub, path: str) -> dict:
    status, answer = github.get(path)
    if status != 200:
        raise ce.CheckError(f"GET {path} answered HTTP {status}")
    return answer


def main_commit(github: ce.GitHub, repository: str) -> str:
    """The commit the branch `main` of `repository` is on."""
    sha = str((_get(github, f"repos/{repository}/git/ref/heads/main").get("object") or {}).get("sha", ""))
    if not ce.FULL_SHA.fullmatch(sha):
        raise ce.CheckError(f"{repository} has no branch main")
    return sha


def source_file(github: ce.GitHub, source: str, path: str, sha: str) -> bytes:
    """The content of a file of the source repository at a commit."""
    answer = _get(github, f"repos/{source}/contents/{path}?ref={sha}")
    try:
        content = base64.b64decode(answer.get("content") or "")
    except (binascii.Error, ValueError):
        content = b""
    if not content:
        raise ce.CheckError(f"{path} at {sha} has no content")
    return content


def _time(value: object) -> datetime.datetime:
    """A time of the REST API; anything else is a ValueError."""
    time = datetime.datetime.fromisoformat(str(value))
    if time.tzinfo is None:
        raise ValueError("a time without a zone")
    return time


def _store(run: dict, artifacts: list[dict]) -> Store | None:
    """The store the trusted run `run` made: its one artifact with a store's name, uploaded while the run went on, with
    the digest the REST API reports. Anything else, such as a second artifact of that kind, is no store."""
    named = [artifact for artifact in artifacts if ARTIFACT.fullmatch(str(artifact.get("name", "")))]
    if len(named) != 1:
        return None
    artifact = named[0]
    try:
        expires = _time(artifact.get("expires_at"))
        in_time = _time(run.get("run_started_at")) <= _time(artifact.get("created_at")) <= _time(run.get("updated_at"))
    except ValueError:
        return None
    size, artifact_id = artifact.get("size_in_bytes"), artifact.get("id")
    usable = (in_time and DIGEST.fullmatch(str(artifact.get("digest", ""))) and artifact.get("expired") is False
              and isinstance(size, int) and 0 < size <= MAX_STORE_BYTES and isinstance(artifact_id, int)
              and (artifact.get("workflow_run") or {}).get("id") == run["id"])
    return Store(artifact_id, artifact["digest"], artifact["name"], expires) if usable else None


def stores(github: ce.GitHub, media: str) -> list[Store]:
    """The stores there are, newest first: only artifacts of successful runs of the store workflow of `media` itself,
    started by its schedule or by hand on `main`, at a commit on the history of `main`. Any run can upload an artifact
    of any name; what makes one trustworthy is the run it belongs to."""
    head = main_commit(github, media)
    workflow = STORE_WORKFLOW.rsplit("/", 1)[1]
    query = f"branch=main&status=success&per_page={MAX_RUNS}"
    runs = _get(github, f"repos/{media}/actions/workflows/{workflow}/runs?{query}").get("workflow_runs") or []
    found = []
    for run in runs:
        if ce.run_problems(run, media, STORE_WORKFLOW, EVENTS) or not isinstance(run.get("id"), int):
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        answer = _get(github, f"repos/{media}/actions/runs/{run['id']}/artifacts?per_page=100")
        store = _store(run, answer.get("artifacts") or [])
        # From the run's commit to the head of main: `ahead` when main has moved on from it.
        if store and _get(github, f"repos/{media}/compare/{run['head_sha']}...{head}").get("status") in (
                "ahead", "identical"):
            found.append(store)
    return found


def find(github: ce.GitHub, source: str, media: str, sha: str) -> Store | None:
    """The store for the render of `sha`: the one made for its dependency checksums, else the newest one."""
    if not ce.FULL_SHA.fullmatch(sha):
        raise ce.CheckError("SHA is not a full commit SHA")
    checksums = hashlib.sha256(source_file(github, source, CHECKSUMS, sha)).hexdigest()
    found = stores(github, media)
    exact = [store for store in found if ARTIFACT.fullmatch(store.name)["checksums"] == checksums]
    return next(iter(exact or found), None)


def plan(github: ce.GitHub, source: str, media: str, now: datetime.datetime, by_hand: bool) -> tuple[str, bool]:
    """The head of `main` of the source repository, and whether it lacks a store that lasts or the run was started by
    hand."""
    sha = main_commit(github, source)
    version = GRADLE_VERSION.search(source_file(github, source, RENDER_WORKFLOW, sha).decode("utf-8"))
    if not version:
        raise ce.CheckError(f"{RENDER_WORKFLOW} of {source} names no Gradle version")
    name = f"dependencies-{version[1]}-{hashlib.sha256(source_file(github, source, CHECKSUMS, sha)).hexdigest()}"
    lasting = any(store.name == name and store.expires - now > RENEW_BEFORE for store in stores(github, media))
    return sha, by_hand or not lasting


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("find", "plan"))
    command = parser.parse_args(argv).command
    try:
        source, media = ce._repositories()
        github = ce.GitHub(os.environ.get("GITHUB_TOKEN") or None)
        if command == "plan":
            by_hand = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            sha, needed = plan(github, source, media, datetime.datetime.now(datetime.timezone.utc), by_hand)
            output = f"sha={sha}\nneeded={str(needed).lower()}\n"
            print(f"{source}@{sha}: {'a new store is made' if needed else 'its store is current'}.")
        else:
            store, problem = None, "there is none"
            try:
                store = find(github, source, media, os.environ.get("SHA", ""))
            except Exception as error:  # also a connection cut in the middle of an answer
                problem = str(error) or type(error).__name__
            if store:
                print(f"Dependency store: {store.name}, artifact {store.artifact_id}.")
            else:
                ce.Report(warnings=[f"The render runs without a dependency store: {problem}"]).print()
            output = f"dependency_store={store.reference if store else 'none'}\n"
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(output)
    except ce.CheckError as error:
        ce.Report(errors=[str(error)]).print()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
