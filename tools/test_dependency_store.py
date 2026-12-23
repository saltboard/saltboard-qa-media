# SPDX-FileCopyrightText: 2026 Bartłomiej Krukowski and the Saltboard contributors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests of dependency_store.py against a fake REST API."""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import http.client
import io
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import check_evidence as ce
import dependency_store as ds
from test_check_evidence import MEDIA, SOURCE

SHA = "a" * 40
MEDIA_MAIN = "b" * 40
RUN_COMMIT = "c" * 40
CHECKSUMS = b"<verification-metadata/>"
HASH = hashlib.sha256(CHECKSUMS).hexdigest()
NAME = f"dependencies-9.6.1-{HASH}"
DIGEST = f"sha256:{'d' * 64}"
NOW = datetime.datetime(2026, 12, 23, tzinfo=datetime.timezone.utc)


def store_run(run_id=1, **changes):
    run = {"id": run_id, "repository": {"full_name": MEDIA}, "head_repository": {"full_name": MEDIA},
           "path": ds.STORE_WORKFLOW, "event": "schedule", "head_branch": "main", "head_sha": RUN_COMMIT,
           "status": "completed", "conclusion": "success", "run_started_at": "2026-12-21T02:17:00Z",
           "updated_at": "2026-12-21T02:23:00Z"}
    return {**run, **changes}


def artifact(run_id=1, **changes):
    values = {"id": 70 + run_id, "name": NAME, "digest": DIGEST, "size_in_bytes": 100, "expired": False,
              "created_at": "2026-12-21T02:22:00Z", "expires_at": "2027-01-20T02:22:00Z",
              "workflow_run": {"id": run_id}}
    return {**values, **changes}


class FakeGitHub:
    """Answers by path; `runs` maps each run to its artifacts, newest first."""

    def __init__(self, runs=(), compare="ahead", answers=None):
        self.answers = {
            f"repos/{SOURCE}/git/ref/heads/main": {"object": {"sha": SHA}},
            f"repos/{MEDIA}/git/ref/heads/main": {"object": {"sha": MEDIA_MAIN}},
            f"repos/{MEDIA}/compare/{RUN_COMMIT}...{MEDIA_MAIN}": {"status": compare},
            f"repos/{MEDIA}/actions/workflows/dependency-store.yml/runs?branch=main&status=success"
            f"&per_page={ds.MAX_RUNS}": {"workflow_runs": [run for run, _ in runs]},
            self.content(ds.CHECKSUMS): self.file(CHECKSUMS),
            self.content(ds.RENDER_WORKFLOW): self.file(b'env:\n  GRADLE_VERSION: "9.6.1"\n'),
            **{f"repos/{MEDIA}/actions/runs/{run['id']}/artifacts?per_page=100": {"artifacts": artifacts}
               for run, artifacts in runs},
            **(answers or {}),
        }

    @staticmethod
    def content(path):
        return f"repos/{SOURCE}/contents/{path}?ref={SHA}"

    @staticmethod
    def file(data):
        return {"content": base64.encodebytes(data).decode()}

    def get(self, path):
        return (200, self.answers[path]) if path in self.answers else (404, {})


class FindTest(unittest.TestCase):
    def found(self, github):
        store = ds.find(github, SOURCE, MEDIA, SHA)
        return store and store.reference

    def test_exact_store_wins_over_a_newer_one(self):
        other = artifact(2, name=f"dependencies-9.6.1-{'e' * 64}")
        github = FakeGitHub([(store_run(2), [other]), (store_run(1), [artifact(1)])])
        self.assertEqual(self.found(github), f"71@{DIGEST}")

    def test_newest_store_without_an_exact_one(self):
        others = [(store_run(n), [artifact(n, name=f"dependencies-9.6.1-{str(n) * 64}")]) for n in (3, 2)]
        self.assertEqual(self.found(FakeGitHub(others)), f"73@{DIGEST}")

    def test_no_store(self):
        self.assertIsNone(self.found(FakeGitHub()))
        self.assertIsNone(self.found(FakeGitHub([(store_run(), [])])))

    def test_untrusted_runs_are_skipped(self):
        cases = {
            "another workflow": {"path": ce.PUBLISH_WORKFLOW},
            "a push": {"event": "push"},
            "a pull request": {"event": "pull_request"},
            "another branch": {"head_branch": "feature"},
            "a fork": {"head_repository": {"full_name": "fork/repo"}},
            "another repository": {"repository": {"full_name": "other/repo"}},
            "no commit": {"head_sha": "main"},
            "still running": {"status": "in_progress", "conclusion": None},
            "failed": {"conclusion": "failure"},
            "cancelled": {"conclusion": "cancelled"},
            "no start": {"run_started_at": None},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.found(FakeGitHub([(store_run(**change), [artifact()])])))
        self.assertIsNotNone(self.found(FakeGitHub([(store_run(event="workflow_dispatch"), [artifact()])])))

    def test_a_commit_outside_main_is_skipped(self):
        for status in ("diverged", "behind"):
            with self.subTest(status):
                self.assertIsNone(self.found(FakeGitHub([(store_run(), [artifact()])], compare=status)))

    def test_unusable_artifacts_are_skipped(self):
        cases = {
            "expired": {"expired": True},
            "no digest": {"digest": None},
            "another digest": {"digest": "md5:0"},
            "another name": {"name": "qa-screenshots-1"},
            "a longer name": {"name": f"{NAME}\nneeded=x"},
            "of another run": {"workflow_run": {"id": 9}},
            "too large": {"size_in_bytes": ds.MAX_STORE_BYTES + 1},
            "no size": {"size_in_bytes": None},
            "no expiry": {"expires_at": None},
            "made before its run": {"created_at": "2026-12-21T02:16:59Z"},
            "made after its run": {"created_at": "2026-12-21T02:23:01Z"},
            "no time": {"created_at": None},
            "a time without a zone": {"created_at": "2026-12-21T02:22:00"},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.found(FakeGitHub([(store_run(), [artifact(**change)])])))

    def test_a_second_store_in_the_same_run_makes_both_unusable(self):
        second = artifact(id=99, name=f"dependencies-9.6.1-{'e' * 64}")
        self.assertIsNone(self.found(FakeGitHub([(store_run(), [artifact(), second])])))
        self.assertIsNone(self.found(FakeGitHub([(store_run(), [artifact(), artifact(id=99)])])))
        images = artifact(id=99, name="dependency-store-render-1")
        self.assertEqual(self.found(FakeGitHub([(store_run(), [images, artifact()])])), f"71@{DIGEST}")

    def test_a_commit_without_checksums(self):
        with self.assertRaises(ce.CheckError):
            self.found(FakeGitHub(answers={FakeGitHub.content(ds.CHECKSUMS): {}}))


class PlanTest(unittest.TestCase):
    def test_needed_until_a_lasting_store_for_the_checksums_and_gradle_version_exists(self):
        cases = {
            "none": ([], True),
            "current": ([artifact()], False),
            "expires soon": ([artifact(expires_at="2026-12-29T00:00:00Z")], True),
            "other checksums": ([artifact(name=f"dependencies-9.6.1-{'e' * 64}")], True),
            "other Gradle version": ([artifact(name=f"dependencies-9.6.0-{HASH}")], True),
        }
        for name, (artifacts, needed) in cases.items():
            with self.subTest(name):
                github = FakeGitHub([(store_run(), artifacts)])
                self.assertEqual(ds.plan(github, SOURCE, MEDIA, NOW, by_hand=False), (SHA, needed))
                self.assertEqual(ds.plan(github, SOURCE, MEDIA, NOW, by_hand=True), (SHA, True))

    def test_no_gradle_version(self):
        github = FakeGitHub(answers={FakeGitHub.content(ds.RENDER_WORKFLOW): FakeGitHub.file(b"env:\n")})
        with self.assertRaisesRegex(ce.CheckError, "Gradle version"):
            ds.plan(github, SOURCE, MEDIA, NOW, by_hand=False)


class MainTest(unittest.TestCase):
    def run_main(self, command, github):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "output"
            env = {"SOURCE_REPOSITORY": SOURCE, "MEDIA_REPOSITORY": MEDIA, "SHA": SHA, "GITHUB_OUTPUT": str(output)}
            with mock.patch.dict(os.environ, env), mock.patch.object(ce, "GitHub", return_value=github), \
                    mock.patch.object(ce.Report, "print", autospec=True) as report, \
                    contextlib.redirect_stdout(io.StringIO()):
                code = ds.main([command])
            messages = [message for call in report.call_args_list for message in call.args[0].warnings]
            return code, output.read_text(encoding="utf-8") if output.exists() else "", messages

    def test_find(self):
        code, output, _ = self.run_main("find", FakeGitHub([(store_run(), [artifact()])]))
        self.assertEqual((code, output), (0, f"dependency_store=71@{DIGEST}\n"))

    def test_find_never_fails_the_render(self):
        broken = FakeGitHub()
        broken.answers.clear()
        cut = mock.Mock(spec=ce.GitHub)
        cut.get.side_effect = http.client.IncompleteRead(b"{", 999)
        odd = FakeGitHub(answers={FakeGitHub.content(ds.CHECKSUMS): ["not an object"]})
        for github in (FakeGitHub(), broken, cut, odd):
            code, output, warnings = self.run_main("find", github)
            self.assertEqual((code, output), (0, "dependency_store=none\n"))
            self.assertRegex("".join(warnings), "without a dependency store")

    def test_plan(self):
        code, output, _ = self.run_main("plan", FakeGitHub())
        self.assertEqual((code, output), (0, f"sha={SHA}\nneeded=true\n"))
        broken = FakeGitHub()
        broken.answers.clear()
        self.assertEqual(self.run_main("plan", broken)[0], 1)


if __name__ == "__main__":
    unittest.main()
