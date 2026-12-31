# SPDX-FileCopyrightText: 2026 Bartłomiej Krukowski and the Saltboard contributors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests of publish_evidence.py. Every fixture is synthetic: tiny WebP images, a throwaway git repository for the
source commits and a fake REST API that records the calls."""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import tempfile
import unittest
import urllib.parse
import zipfile
from typing import ClassVar
from unittest import mock

import check_evidence as ce
import publish_evidence as pe
from test_check_evidence import MEDIA, SOURCE, webp

SHA = "e89bdb3" + "0" * 33
RUN_ID = "49100000042"
TODAY = datetime.date(2026, 12, 20)
SETTINGS = {"screen": "activities", "data_set": "typical-day", "state": "loaded", "app_settings": "",
            "languages": "de, pl, fr, en", "system": "font_scale=1.0 screen=411x914 density=xxhdpi theme=light",
            "seed": "", "values": "", "scroll_to": ""}
# Three sets, two of them of one screen, so only the set tells their images apart.
SETS = [dict(SETTINGS), {**SETTINGS, "app_settings": "units=imperial"}, {**SETTINGS, "screen": "week"}]
CONTEXT = {"GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_RUN_ID": RUN_ID}


def plan(**changes) -> pe.Plan:
    values = {"number": 186, "kind": "pr", "sha": SHA, "reason": "merge", "ref": "", "description":
              "activities-de-pl-fr-en", "date": "2026-12-20", "run_id": RUN_ID, "sets": [dict(SETTINGS)]}
    values.update(changes)
    return pe.Plan(**values)


def inputs(**changes) -> dict[str, str]:
    env = {**CONTEXT, "INPUT_NUMBER": "186"}
    env.update({f"INPUT_{key.upper()}": value for key, value in SETTINGS.items()})
    env.update({f"INPUT_{key.upper()}": value for key, value in changes.items()})
    return env


def image_names(count: int = 2, screen: str = "activities") -> list[str]:
    languages = ["de", "pl", "fr", "en", "ar", "ja"]
    return [f"{screen}_typical-day_loaded_{languages[i % 6]}_fs{100 + i}_411x914_light.webp" for i in range(count)]


def write_zip(path: pathlib.Path, files: dict[str, bytes]) -> pathlib.Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


class FakeCommits:
    def __init__(self, refs=None, commits=None):
        self.refs = refs or {}
        self.commits = set(commits or self.refs.values())

    def resolve(self, name):
        return self.refs.get(name)


class FakeGitHub:
    """The REST calls of the publish tool: issues and pulls of the source repository, and a recording write API."""

    def __init__(self, kinds=None, pulls=None, answers=None):
        self.kinds = kinds if kinds is not None else {186: "pr", 185: "issue", 190: "pr"}
        self.pulls = pulls or {}
        self.answers = answers or {}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.blobs: dict[str, bytes] = {}
        self.pull_head = None

    def item_kind(self, repository, number):
        assert repository == SOURCE
        return self.kinds.get(number)

    def pull(self, repository, number):
        if repository == MEDIA:
            return {"head": {"sha": self.pull_head}}
        if number not in self.pulls:
            raise ce.CheckError("HTTP 404")
        return self.pulls[number]

    def get(self, path):
        return self.send("GET", path)

    def send(self, method, path, body=None):
        self.calls.append((method, path, body))
        for (answer_method, pattern), answer in self.answers.items():
            if answer_method == method and re.fullmatch(pattern, path):
                return answer(body) if callable(answer) else answer
        if method == "POST" and path.endswith("/git/blobs"):
            data = base64.b64decode(body["content"])
            sha = pe.git_blob_sha(data)
            self.blobs[sha] = data
            return 201, {"sha": sha}
        if method == "POST" and path.endswith("/git/trees"):
            return 201, {"sha": hashlib.sha1(json.dumps(body).encode()).hexdigest()}
        if method == "POST" and path.endswith("/git/commits"):
            return 201, {"sha": hashlib.sha1(json.dumps(body).encode()).hexdigest()}
        if method == "POST" and path.endswith("/git/refs"):
            return 201, {}
        if method == "POST" and path.endswith("/pulls"):
            return 201, {"number": 12}
        if method == "PATCH" and "/git/refs/heads/" in path:
            self.pull_head = body["sha"]
            return 200, {}
        if method == "GET" and path.startswith(f"repos/{MEDIA}/actions/runs?"):
            query = dict(urllib.parse.parse_qsl(path.split("?", 1)[1]))
            return 200, {"workflow_runs": [checks_run(branch=query["branch"], head=query["head_sha"])]}
        if method == "POST" and path.endswith("/approve"):
            return 201, {}
        return 404, {}


def checks_run(run_id=77, branch="b", head="c" * 40, status="action_required", conclusion="action_required",
               **changes) -> dict:
    """A `pull_request` run of Checks on an evidence branch, by github-actions[bot], waiting for approval."""
    run = {"id": run_id, "event": "pull_request", "path": ".github/workflows/checks.yml", "head_sha": head,
           "head_branch": branch, "repository": {"full_name": MEDIA}, "head_repository": {"full_name": MEDIA},
           "actor": {"login": "github-actions[bot]"}, "triggering_actor": {"login": "github-actions[bot]"},
           "status": status, "conclusion": conclusion}
    run.update(changes)
    return run


def pull_request(state="open", head=SHA, merged_at=None, merge_commit_sha=None, base=SOURCE):
    return {"state": state, "head": {"sha": head}, "merged_at": merged_at, "merge_commit_sha": merge_commit_sha,
            "base": {"repo": {"full_name": base}}}


class SettingsTest(unittest.TestCase):
    def test_valid(self):
        for changes in ({}, {"app_settings": "use_floating_bar=on, units=imperial clock_format=24h"},
                        {"languages": "all"}, {"languages": "zh-Hans pt-BR,en-XA"},
                        {"system": "font_scale=0.85,2.0;screen=360x800dp theme=light,dark battery_saver=on"},
                        {"system": "date=2026-12-29 time=1530"},
                        {"system": ""}, {"state": "429"}, {"screen": "metric-heart-rate"},
                        {"seed": "random"}, {"seed": "0"}, {"seed": "999999999"},
                        {"values": "steps=123456, resting_hr=38 sleep_score=0,weight_kg=72.5"},
                        {"scroll_to": "top, body-battery end,1800"}, {"scroll_to": "1800dp"},
                        {"screen": "activities-filtered"}, {"screen": "licence-text"}):
            with self.subTest(changes=changes):
                self.assertEqual(pe.validate_settings({**SETTINGS, **changes})[1], [])

    def test_stripped(self):
        settings, problems = pe.validate_settings({**SETTINGS, "languages": "  en, ar \n"})
        self.assertEqual((settings["languages"], problems), ("en, ar", []))

    def test_refused(self):
        bad = [
            {"screen": ""}, {"screen": "Today"}, {"screen": "today week"}, {"data_set": "a_b"}, {"state": "x" * 65},
            {"languages": ""}, {"languages": "ALL"}, {"languages": "e"}, {"languages": "en;ar"},
            {"app_settings": "units"}, {"app_settings": "units=`x`"}, {"app_settings": "a=b@c"},
            {"app_settings": "a=#1"}, {"app_settings": "a=<b>"}, {"app_settings": "a=[b](c)"},
            {"app_settings": "a=b\nc=d"}, {"app_settings": "x=www.example.com"},
            {"system": "theme"}, {"system": "theme=light,,dark"}, {"system": "theme=light|dark"},
            {"system": "date=-1"}, {"system": "date=2026-12-29-2026-12-29"}, {"system": "-date=2026-12-29"},
            {"system": "x" * 300},
            {"seed": "RANDOM"}, {"seed": "-1"}, {"seed": "1234567890"}, {"seed": "1e9"}, {"seed": "12 34"},
            {"values": "steps"}, {"values": "steps=-1"}, {"values": "Steps=1"}, {"values": "steps=1e9"},
            {"values": "steps=1;sleep_score=2"}, {"values": "steps=`1`"}, {"values": "a=1.2345"},
            {"scroll_to": "Weight"}, {"scroll_to": "body_battery"}, {"scroll_to": "a--b"}, {"scroll_to": ","},
            {"scroll_to": "x" * 33}, {"scroll_to": ",".join(f"card-{i}" for i in range(11))},
            {"scroll_to": "end;top"},
        ]
        for changes in bad:
            with self.subTest(changes=changes):
                _, problems = pe.validate_settings({**SETTINGS, **changes})
                self.assertTrue(problems)
                # A problem names the input, never echoes its value.
                for problem in problems:
                    for value in changes.values():
                        if len(value) > 3:
                            self.assertNotIn(value, problem)

    def test_image_count(self):
        self.assertEqual(pe.image_count(SETTINGS), 4)
        self.assertIsNone(pe.image_count({**SETTINGS, "languages": "all"}))
        settings = {**SETTINGS, "languages": "en, EN, ar",
                    "system": "font_scale=1.0,1.00,2 screen=360x800,360X800dp,411x914 theme=light,dark"}
        self.assertEqual(pe.image_count(settings), 2 * 2 * 2 * 2)
        # A later item replaces an earlier one, as in the render.
        self.assertEqual(pe.image_count({**SETTINGS, "system": "theme=light,dark theme=dark"}), 4)
        self.assertEqual(pe.image_count({**SETTINGS, "system": ""}), 4)
        # Each scroll position multiplies the count; a repeat is one position, as in the render.
        self.assertEqual(pe.image_count({**SETTINGS, "scroll_to": "top, weight, end, 1800, 01800dp, end"}), 4 * 4)
        self.assertEqual(pe.image_count({**SETTINGS, "scroll_to": ""}), 4)

    def test_share_image_count(self):
        share = {**SETTINGS, "screen": "share-image", "languages": "en"}
        self.assertEqual(pe.image_count(share), 1)
        listed = "share_style=sunset.night.lagoon, share_format=story.post share_scene=default.winter, surf_mode=on"
        self.assertEqual(pe.validate_settings({**share, "app_settings": listed})[1], [])
        self.assertEqual(pe.image_count({**share, "app_settings": listed}), 3 * 2 * 2)
        # Only the render knows how many values `all` stands for.
        self.assertEqual(pe.image_count({**share, "app_settings": "share_parts=2.3, share_name=on.off"}), 2 * 2)
        self.assertIsNone(pe.image_count({**share, "app_settings": "share_sport=all"}))
        # The choices belong to the share screens only (the render refuses them elsewhere).
        self.assertEqual(pe.image_count({**SETTINGS, "app_settings": "share_style=all"}), 4)

    def test_scroll_positions(self):
        self.assertEqual(pe.scroll_positions(""), [None])
        self.assertEqual(pe.scroll_positions("top, body-battery end,1800, 01800dp"),
                         [None, "body-battery", "end", "1800dp"])
        # Digits are always an offset, as in the render (which refuses 0).
        self.assertEqual(pe.scroll_positions("0"), ["0dp"])

    def test_sets(self):
        shared = {**SETTINGS, "languages": "en, ar"}
        for text in ("", " \n", "[{}]"):
            with self.subTest(text=text):
                self.assertEqual(pe.read_sets(text, shared), ([shared], []))
        sets, problems = pe.read_sets('[{}, {"screen": "week", "system": ""}, {"languages": " pl "}]', shared)
        self.assertEqual((sets, problems), ([shared, {**shared, "screen": "week", "system": ""},
                                             {**shared, "languages": "pl"}], []))
        # A set's problem names the set and the input, never its value.
        _, problems = pe.read_sets('[{}, {"screen": "`week`", "seed": "abc"}]', shared)
        self.assertEqual([problem.split(":")[:2] for problem in problems], [["set 2", " screen"], ["set 2", " seed"]])
        self.assertNotIn("week`", "".join(problems))

    def test_refused_sets(self):
        nine = json.dumps([{}] * pe.MAX_SETS)
        self.assertEqual(pe.read_sets(nine, SETTINGS)[1], [])
        for text in ("week", "{}", "[]", "[[]]", "[1]", '["week"]', "null", "[{}", "[{}] [{}]", '[{"seed": 7}]',
                     '[{"screen": null}]', '[{"zoom": "2"}]', '[{"sets": "[]"}]', '[{"screen": "a", "screen": "b"}]',
                     json.dumps([{}] * (pe.MAX_SETS + 1)), "[{}" + " " * pe.MAX_SETS_LENGTH + "]", "[" * 4000):
            with self.subTest(text=text[:40]):
                sets, problems = pe.read_sets(text, SETTINGS)
                self.assertEqual((sets, len(problems)), ([], 1))
                self.assertTrue(problems[0].startswith("sets: "))

    def test_default_description(self):
        self.assertEqual(pe.default_description([SETTINGS]), "activities-de-pl-fr-en")
        self.assertEqual(pe.default_description([{**SETTINGS, "languages": "all"}]), "activities-all")
        self.assertEqual(pe.default_description([{**SETTINGS, "languages": "zh-Hans, en, EN"}]),
                         "activities-zh-hans-en")
        self.assertEqual(pe.default_description([SETTINGS, {**SETTINGS, "screen": "week"}, SETTINGS]),
                         "activities-week-3-sets")


class InputTest(unittest.TestCase):
    def test_valid(self):
        values, _, problems = pe.read_inputs(inputs(ref="feature/x-1.2", description="week-sleep-card"))
        self.assertEqual(problems, [])
        self.assertEqual((values["number"], values["ref"], values["description"]),
                         ("186", "feature/x-1.2", "week-sleep-card"))

    def test_refused(self):
        bad = [{"number": "0"}, {"number": "1234567"}, {"number": "12a"}, {"number": ""},
               {"ref": "-c"}, {"ref": "a..b"}, {"ref": ".hidden"}, {"ref": "a/.b"}, {"ref": "a//b"}, {"ref": "a.lock"},
               {"ref": "main~1"}, {"ref": "HEAD@{1}"}, {"ref": ":/fix"}, {"ref": "a b"}, {"ref": "www.example.com"},
               {"ref": "x" * 201}, {"description": "Week"}, {"description": "a-b-c-d-e-f"},
               {"description": "week_sleep"}, {"description": "-week"}, {"screen": "x`y"}]
        for changes in bad:
            with self.subTest(changes=changes):
                *_, problems = pe.read_inputs(inputs(**changes))
                self.assertTrue(problems)


class PlanTest(unittest.TestCase):
    def test_names(self):
        p = plan()
        self.assertEqual(p.top, "000186-pr")
        self.assertEqual(p.subfolder, f"2026-12-20_{RUN_ID}_e89bdb3_activities-de-pl-fr-en")
        self.assertEqual(p.path, f"evidence/000186-pr/{p.subfolder}")
        self.assertEqual(p.branch, f"evidence/000186-pr/{p.subfolder}")
        self.assertEqual(p.artifact_name, f"qa-screenshots-{RUN_ID}")
        self.assertEqual(p.title(SOURCE), f"test(evidence): activities-de-pl-fr-en ({SOURCE}#186)")
        self.assertTrue(ce.SUBFOLDER.fullmatch(p.subfolder) and ce.NUMBER_FOLDER.fullmatch(p.top))
        self.assertTrue(pe.BRANCH.fullmatch(p.branch))
        # The title passes the "PR title and commits" check of checks.yml, even at the longest description.
        title_check = re.compile(r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)"
                                 r"(\([a-z0-9._/-]+\))?!?: [^ ].{0,99}$")
        longest = plan(number=999999, description="a" * 64)
        self.assertTrue(title_check.match(longest.title("saltboard/saltboard")))

    def test_json_round_trip(self):
        for p in (plan(reason="ref", ref="main"), plan(sets=SETS)):
            self.assertEqual(pe.Plan.from_json(p.to_json()), p)

    def test_render_settings(self):
        # One set: the settings alone, which a commit without `sets` renders too.
        self.assertEqual(json.loads(plan().render_settings), SETTINGS)
        settings = json.loads(plan(sets=SETS).render_settings)
        self.assertEqual(list(settings), ["sets"])
        self.assertEqual(json.loads(settings["sets"]),
                         [{key: value for key, value in item.items() if value} for item in SETS])

    def test_tampered(self):
        cases = [{"number": "186"}, {"number": 0}, {"kind": "issues"}, {"sha": "E" * 40}, {"reason": "ref"},
                 {"reason": "merge", "ref": "main"}, {"ref": "-x", "reason": "ref"}, {"description": "a_b"},
                 {"date": "2026-13-01"}, {"run_id": "0"}, {"sets": [{**SETTINGS, "extra": ""}]},
                 {"sets": [{**SETTINGS, "app_settings": "a=`b`"}]}, {"sets": [{**SETTINGS, "languages": " en"}]},
                 {"sets": []}, {"sets": dict(SETTINGS)}, {"sets": [dict(SETTINGS)] * 10}]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ce.CheckError):
                pe.Plan.from_json(json.dumps({**json.loads(plan().to_json()), **changes}))
        for text in ("", "[]", "{}"):
            with self.assertRaises(ce.CheckError):
                pe.Plan.from_json(text)


class SourceCommitsTest(unittest.TestCase):
    """A real (throwaway) git repository: branches and tags are found, a commit only a pull request ref reaches is
    not."""

    @staticmethod
    def git(repo, *args):
        result = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
        return result.stdout.strip()

    def test_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "source"
            repo.mkdir()
            env = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
            self.git(repo, "init", "-q", "-b", "main")
            self.git(repo, *env, "commit", "-q", "--allow-empty", "-m", "one")
            first = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, *env, "commit", "-q", "--allow-empty", "-m", "two")
            main = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "tag", "v1", first)
            self.git(repo, "branch", "feature/x", first)
            self.git(repo, *env, "commit", "-q", "--allow-empty", "-m", "fork only")
            fork = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "update-ref", "refs/pull/7/head", fork)
            self.git(repo, "reset", "-q", "--hard", main)
            commits = pe.SourceCommits(repo.as_uri(), pathlib.Path(tmp) / "clone.git")
            self.assertEqual(commits.resolve("main"), main)
            self.assertEqual(commits.resolve("refs/heads/main"), main)
            self.assertEqual(commits.resolve("v1"), first)
            self.assertEqual(commits.resolve("feature/x"), first)
            self.assertEqual(commits.resolve(first[:9]), first)
            self.assertEqual(commits.resolve(first), first)
            self.assertIsNone(commits.resolve(fork))
            self.assertIsNone(commits.resolve("missing"))
            self.assertEqual(commits.commits, {first, main})


class ResolveTest(unittest.TestCase):
    MAIN = "a" * 40
    MERGE = "b" * 40

    def resolve(self, env, github=None, commits=None):
        github = github or FakeGitHub(pulls={186: pull_request("closed", merged_at="2026-12-14T10:00:00Z",
                                                                merge_commit_sha=self.MERGE)})
        commits = commits or FakeCommits({"refs/heads/main": self.MAIN, "main": self.MAIN},
                                         {self.MAIN, self.MERGE})
        return pe.resolve(env, github, lambda: commits, SOURCE, MEDIA, TODAY)

    def test_merged_pull_request(self):
        p = self.resolve(inputs())
        self.assertEqual((p.sha, p.reason, p.kind, p.date), (self.MERGE, "merge", "pr", "2026-12-20"))
        self.assertEqual(p.description, "activities-de-pl-fr-en")

    def test_open_pull_request(self):
        github = FakeGitHub(pulls={186: pull_request("open", head="c" * 40)})
        self.assertEqual(self.resolve(inputs(), github).sha, "c" * 40)
        self.assertEqual(self.resolve(inputs(), github).reason, "head")
        # The current head of the open pull request is accepted as a ref too, also when only a fork has it.
        self.assertEqual(self.resolve(inputs(ref="c" * 40), github).reason, "ref")

    def test_closed_pull_request_needs_a_ref(self):
        github = FakeGitHub(pulls={186: pull_request("closed")})
        with self.assertRaisesRegex(ce.CheckError, "give a ref"):
            self.resolve(inputs(), github)
        self.assertEqual(self.resolve(inputs(ref="main"), github).sha, self.MAIN)

    def test_merge_commit_not_on_a_branch(self):
        github = FakeGitHub(pulls={186: pull_request("closed", merged_at="x", merge_commit_sha="d" * 40)})
        with self.assertRaisesRegex(ce.CheckError, "no branch or tag"):
            self.resolve(inputs(), github)

    def test_issue(self):
        p = self.resolve(inputs(number="185"))
        self.assertEqual((p.sha, p.reason, p.kind, p.top), (self.MAIN, "main", "issue", "000185-issue"))

    def test_refs(self):
        github = FakeGitHub(pulls={186: pull_request("open", head="c" * 40), 190: pull_request("open", head="e" * 40)})
        p = self.resolve(inputs(ref="refs/pull/190/head"), github)
        self.assertEqual((p.sha, p.reason, p.ref), ("e" * 40, "ref", "refs/pull/190/head"))
        github.pulls[190]["state"] = "closed"
        with self.assertRaisesRegex(ce.CheckError, "not an open pull request"):
            self.resolve(inputs(ref="refs/pull/190/head"), github)
        with self.assertRaisesRegex(ce.CheckError, "not a branch or tag"):
            self.resolve(inputs(ref="f" * 40), github)
        github.pulls[186]["base"]["repo"]["full_name"] = "fork/app"
        with self.assertRaisesRegex(ce.CheckError, "not a pull request into"):
            self.resolve(inputs(), github)

    def test_missing_number(self):
        with self.assertRaisesRegex(ce.CheckError, "does not exist"):
            self.resolve(inputs(number="999"))

    def test_run_context(self):
        for changes, message in (({"GITHUB_REF": "refs/heads/feature"}, "only on main"),
                                 ({"GITHUB_RUN_ATTEMPT": "2"}, "re-run"), ({"GITHUB_RUN_ID": ""}, "run id")):
            with self.subTest(changes=changes), self.assertRaisesRegex(ce.CheckError, message):
                self.resolve({**inputs(), **changes})

    def test_inputs(self):
        with self.assertRaises(pe.InputError):
            self.resolve(inputs(number="x", description="Bad"))
        with self.assertRaisesRegex(pe.InputError, "72 images"):
            self.resolve(inputs(languages="en ar de pl fr ja", system="font_scale=1,2 screen=360x800,411x914,600x960"
                                " theme=light,dark,light"))
        long_languages = "en, pl, ar, ru, de, es, fr, zh-Hans, zh-Hant, ja, pt-BR, in, en-XA, ar-XB"
        with self.assertRaisesRegex(pe.InputError, "give a description"):
            self.resolve(inputs(languages=long_languages, screen="metric-body-battery"))
        self.assertEqual(self.resolve(inputs(languages=long_languages, description="all-languages")).description,
                         "all-languages")

    def test_sets(self):
        p = self.resolve(inputs(sets='[{}, {"screen": "week", "languages": "en"}]'))
        self.assertEqual(p.sets, [SETTINGS, {**SETTINGS, "screen": "week", "languages": "en"}])
        self.assertEqual(p.description, "activities-week-2-sets")
        with self.assertRaisesRegex(pe.InputError, "set 2: screen"):
            self.resolve(inputs(sets='[{}, {"screen": "Week"}]'))
        # The images of all sets count together; those of `all` languages only the validator can count.
        windows = '{"system": "screen=360x800,411x914,600x960 theme=light,dark font_scale=1.0,2.0"}'
        with self.assertRaisesRegex(pe.InputError, "96 images"):
            self.resolve(inputs(sets=f'[{windows}, {{"languages": "all"}}, {windows}]'))
        self.assertEqual(len(self.resolve(inputs(sets=f'[{windows}, {{"languages": "all"}}]')).sets), 2)
        # The render workflow takes at most 8192 characters.
        long = ", ".join(f"use_setting_{i}=on" for i in range(12))
        self.assertLess(len(long), pe.MAX_INPUT_LENGTH)
        nine = json.dumps([{"languages": "en"}] * 9)
        self.assertEqual(len(self.resolve(inputs(app_settings=long, sets=nine)).sets), 9)
        with self.assertRaisesRegex(pe.InputError, "longer than 8192"):
            self.resolve(inputs(app_settings=long, languages=", ".join(["en"] * 60), values=", ".join(["steps=1"] * 28),
                                scroll_to=", ".join(["top"] * 50), system=" ".join(["theme=light"] * 21), sets=nine))

    def test_random_seed_is_picked_once(self):
        p = pe.resolve(inputs(seed="random"), FakeGitHub(pulls={186: pull_request(
            "closed", merged_at="2026-12-14T10:00:00Z", merge_commit_sha=self.MERGE)}),
            lambda: FakeCommits({"main": self.MAIN}, {self.MAIN, self.MERGE}), SOURCE, MEDIA, TODAY,
            pick_seed=lambda: "4242")
        self.assertEqual(p.sets[0]["seed"], "4242")
        self.assertEqual(self.resolve(inputs(seed="17")).sets[0]["seed"], "17")
        self.assertEqual(self.resolve(inputs()).sets[0]["seed"], "")
        sets = self.resolve(inputs(seed="random", sets='[{}, {"seed": "17"}, {"screen": "week"}]')).sets
        self.assertEqual((sets[0]["seed"], sets[1]["seed"]), (sets[2]["seed"], "17"))
        self.assertTrue(sets[0]["seed"].isdigit())
        for _ in range(20):
            self.assertTrue(1 <= int(pe.random_seed()) <= pe.MAX_SEED)

    def test_scroll_positions_count_against_the_limit(self):
        with self.assertRaisesRegex(pe.InputError, "80 images"):
            self.resolve(inputs(languages="en ar de pl", system="theme=light,dark",
                                scroll_to="top, 1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, end"))

    def test_existing_subfolder_or_branch(self):
        for pattern in (r".*/contents/.*", r".*/git/ref/heads/.*"):
            github = FakeGitHub(pulls={186: pull_request("open", head="c" * 40)},
                                answers={("GET", pattern): (200, {})})
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ce.CheckError, "already exists"):
                self.resolve(inputs(), github)


class TextTest(unittest.TestCase):
    HASHES: ClassVar[dict] = {name: hashlib.sha256(name.encode()).hexdigest() for name in image_names(3)}

    def test_readme_passes_the_validator(self):
        for p in (plan(), plan(kind="issue", number=185, reason="main"), plan(reason="ref", ref="v1.2"),
                  plan(reason="head", sets=[{**SETTINGS, "system": "", "app_settings": "units=imperial"}])):
            for pull_number in (None, 12):
                with self.subTest(plan=p, pull_number=pull_number):
                    text = pe.subfolder_readme(p, self.HASHES, SOURCE, MEDIA, pull_number)
                    sub = ce.Subfolder(p.top, p.subfolder, p.number, p.kind, p.run_id, p.sha[:7])
                    table, problems = ce.check_readme(text.encode(), sub, SOURCE, MEDIA)
                    self.assertEqual(problems, [])
                    self.assertEqual(table, self.HASHES)
                    self.assertEqual(f"https://github.com/{MEDIA}/pull/12" in text, pull_number == 12)
                    self.assertTrue(text.endswith("|\n"))

    def test_readme_content(self):
        text = pe.subfolder_readme(plan(), self.HASHES, SOURCE, MEDIA, 12)
        self.assertIn(f"<https://github.com/{SOURCE}/pull/186>", text)
        self.assertIn(f"<https://github.com/{SOURCE}/commit/{SHA}>", text)
        self.assertIn(f"<https://github.com/{MEDIA}/actions/runs/{RUN_ID}>", text)
        self.assertIn("the merge commit of the pull request", text)
        self.assertIn(pe.RENDER_WORKFLOW, text)
        self.assertIn("| `system` | `font_scale=1.0 screen=411x914 density=xxhdpi theme=light` |", text)
        self.assertIn("| `app_settings` | empty: the render default |", text)

    def test_sets(self):
        p = plan(sets=SETS)
        hashes = {f"set{n}_{name}": digest for n in (1, 2) for name, digest in self.HASHES.items()}
        text = pe.subfolder_readme(p, hashes, SOURCE, MEDIA, 12)
        sub = ce.Subfolder(p.top, p.subfolder, p.number, p.kind, p.run_id, p.sha[:7])
        self.assertEqual(ce.check_readme(text.encode(), sub, SOURCE, MEDIA), (hashes, []))
        for part in (text, pe.pull_body(p, 6, SOURCE, MEDIA)):
            first, second = part.split("### Set 1\n")[1].split("### Set 2\n")
            self.assertIn("| `screen` | `activities` |", first)
            self.assertIn("| `app_settings` | `units=imperial` |", second)
            self.assertNotIn("empty: the render default", part)

    def test_pull_body(self):
        body = pe.pull_body(plan(), 3, SOURCE, MEDIA)
        self.assertIn(f"Part of {SOURCE}#186", body)
        self.assertIn(f"{SOURCE}@{SHA}", body)
        self.assertIn(f"https://github.com/{MEDIA}/actions/runs/{RUN_ID}", body)
        self.assertIn(f"the merge commit of the pull request {SOURCE}#186", body)
        self.assertIn("3 image(s)", body)
        self.assertIn("- [ ] Synthetic data only; the attribution line (\"Data from Garmin\") is in every image of a "
                      "data screen (screens without Garmin data, such as Settings, have none)", body)
        self.assertNotIn("is in every image\n", body)
        # Never a closing keyword that would close the item in the source repository.
        keywords = r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\b[:\s]+\S*#\d"
        for p in (plan(), plan(reason="head"), plan(reason="ref", ref="main"), plan(kind="issue", reason="main")):
            self.assertIsNone(re.search(keywords, pe.pull_body(p, 1, SOURCE, MEDIA), re.IGNORECASE))


class ArtifactTest(unittest.TestCase):
    def read(self, files, p=None):
        with tempfile.TemporaryDirectory() as tmp:
            return pe.read_artifact(write_zip(pathlib.Path(tmp) / "a.zip", files), p or plan())

    def test_valid(self):
        files = {name: webp(seed=i) for i, name in enumerate(image_names(3))}
        self.assertEqual(self.read(files), files)

    def test_refused(self):
        cases = [
            ({"notes.txt": b"x"}, "is not named"),
            ({image_names(1, "today")[0]: webp()}, "screen, data set and state"),
            ({}, "no images"),
            ({name: webp(seed=i) for i, name in enumerate(
                f"activities_typical-day_loaded_en_fs{85 + i}_411x914_light.webp" for i in range(71))}, "71 images"),
            ({"sub/" + image_names(1)[0]: webp()}, "flat regular file"),
            ({image_names(1)[0].replace(".webp", "_at-weight.webp"): webp()}, "scroll position"),
        ]
        for files, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ce.CheckError, message):
                self.read(files)

    def test_sets(self):
        p = plan(sets=SETS)
        name, week = image_names(1)[0], image_names(1, "week")[0]
        files = {f"set1_{name}": webp(seed=1), f"set2_{name}": webp(seed=2), f"set3_{week}": webp(seed=3)}
        self.assertEqual(self.read(files, p), files)
        for extra, message in ((f"set2_{week}", "screen, data set and state"), (f"set4_{name}", "of a set of this run"),
                               (name, "of a set of this run"), (f"set0_{name}", "is not named"),
                               (f"set1_{name}".replace(".webp", "_at-end.webp"), "scroll position")):
            with self.subTest(extra=extra), self.assertRaisesRegex(ce.CheckError, message):
                self.read({**files, extra: webp()}, p)
        del files[f"set2_{name}"]
        with self.assertRaisesRegex(ce.CheckError, "no images of set 2"):
            self.read(files, p)
        # A run of one set names none.
        with self.assertRaisesRegex(ce.CheckError, "of a set of this run"):
            self.read({f"set1_{name}": webp()})

    def test_share_choices(self):
        def matches(screen, app_settings, name, scroll_to=""):
            settings = {**SETTINGS, "screen": screen, "app_settings": app_settings, "scroll_to": scroll_to}
            return bool(pe.at_pattern(settings).fullmatch(name))

        six = "share_sport=run, share_style=sunset.match-theme, share_format=all"
        self.assertTrue(matches("share-image", "", "run-sunset-story-map"))
        self.assertTrue(matches("share-image", six, "run-match-theme-post-map"))
        self.assertTrue(matches("share-image", "share_sport=open_water", "open-water-sunset-story-map"))
        self.assertTrue(matches("share-image", "share_background=route-only", "run-sunset-story-route-only"))
        for name in ("", "run", "run-night-story-map", "bike-sunset-story-map", "end"):
            with self.subTest(name=name):
                self.assertFalse(matches("share-image", six, name))
        winter = "share_background=map, share_scene=winter"
        self.assertTrue(matches("share-image", winter, "run-sunset-story-map-winter"))
        self.assertFalse(matches("share-image", winter, "run-sunset-story-map"))
        self.assertFalse(matches("share-image", winter, "run-sunset-story-map-desert"))
        self.assertTrue(matches("share-image", winter + ".default", "run-sunset-story-map"))
        self.assertFalse(matches("share-image", "share_background=map, share_scene=default",
                                 "run-sunset-story-map-winter"))
        joined = "share_sport=wakesurf, share_parts=2.3, share_name=off, share_style=sunset"
        self.assertTrue(matches("share-image", joined, "wakesurf-2-parts-sunset-story-map"))
        self.assertFalse(matches("share-image", joined, "wakesurf-4-parts-sunset-story-map"))
        self.assertFalse(matches("share-image", joined, "wakesurf-sunset-story-map"))
        self.assertFalse(matches("share-image", joined, "wakesurf-2-parts-named-sunset-story-map"))
        named = "share_sport=run, share_parts=1.2, share_name=on.off"
        self.assertTrue(matches("share-image", named, "run-sunset-story-map"))
        self.assertTrue(matches("share-image", named, "run-2-parts-named-sunset-story-map"))
        self.assertFalse(matches("share-image", "share_sport=run, share_name=on, share_style=sunset",
                                 "run-sunset-story-map"))
        self.assertTrue(matches("share-screen", "share_parts=3", "3-parts-sunset-story-map-end", "top, end"))
        self.assertFalse(matches("share-screen", "share_parts=3", "2-parts-sunset-story-map"))
        self.assertFalse(matches("share-screen", "share_style=night", "3-parts-night-story-map"))
        self.assertTrue(matches("share-screen", "", ""))
        self.assertTrue(matches("share-screen", "share_style=night", "night-story-map-end", "top, end"))
        self.assertTrue(matches("share-screen", "share_style=night", "night-story-map", "top, end"))
        self.assertFalse(matches("share-screen", "share_style=night, share_background=map", "night-story-map-end"))
        self.assertTrue(matches("share-screen", "share_scene=city.park", "time-of-day-story-map-park"))
        self.assertTrue(matches("share-screen", "share_scene=default.city", "time-of-day-story-map"))
        self.assertFalse(matches("share-screen", "share_scene=city", "time-of-day-story-map-forest"))
        self.assertFalse(matches("share-screen", "share_background=map", "sunset-story-map-city"))
        self.assertFalse(matches("today", "share_style=night", "night-story-map"))

        base = "share-image_typical-day_loaded_en_fs100_1080x1920_light_at-run"
        p = plan(sets=[{**SETTINGS, "screen": "share-image", "app_settings": "share_style=night.lagoon"}])
        files = {f"{base}-{style}-story-map.webp": webp(seed=i) for i, style in enumerate(("night", "lagoon"))}
        self.assertEqual(self.read(files, p), files)
        with self.assertRaisesRegex(ce.CheckError, "share choice"):
            self.read({f"{base}-sunset-story-map.webp": webp()}, p)
        # Over-long names are refused before the share choices are matched.
        with self.assertRaisesRegex(ce.CheckError, "is not named"):
            self.read({f"{base}{'-a' * 200}-night-story-map.webp": webp()}, p)

    def test_scroll_positions(self):
        base = "activities_typical-day_loaded_en_fs100_411x914_light"
        files = {f"{base}.webp": webp(seed=1), f"{base}_at-weight.webp": webp(seed=2), f"{base}_at-1800dp.webp": webp(seed=3)}
        p = plan(sets=[{**SETTINGS, "scroll_to": "top weight 1800"}])
        self.assertEqual(self.read(files, p), files)
        # Without the top among the positions, an image at the top is not of this run.
        with self.assertRaisesRegex(ce.CheckError, "scroll position"):
            self.read(files, plan(sets=[{**SETTINGS, "scroll_to": "weight, 1800"}]))


class PushTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = pathlib.Path(self.tmp.name)
        self.plan = plan()
        folder = self.work / "root" / "evidence" / self.plan.top / self.plan.subfolder
        folder.mkdir(parents=True)
        self.images = {name: webp(seed=i) for i, name in enumerate(image_names(2))}
        for name, data in self.images.items():
            (folder / name).write_bytes(data)
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in self.images.items()}
        (folder / "README.md").write_text(pe.subfolder_readme(self.plan, hashes, SOURCE, MEDIA))
        (self.work / "base.json").write_text(json.dumps({"commit": "1" * 40, "tree": "2" * 40}))

    def tearDown(self):
        self.tmp.cleanup()

    def test_push(self):
        github = FakeGitHub()
        published = pe.push(self.work, self.plan, github, SOURCE, MEDIA, sleep=lambda _: None)
        self.assertEqual(published, pe.Published(12, True, "Approved Checks run 77 of the evidence pull request."))
        steps = [(method, path.split(MEDIA + "/")[1].split("?")[0]) for method, path, _ in github.calls]
        self.assertEqual(steps, [("POST", "git/blobs")] * 3 + [
            ("POST", "git/trees"), ("POST", "git/commits"), ("POST", "git/refs"), ("POST", "pulls"),
            ("POST", "git/blobs"), ("POST", "git/trees"), ("POST", "git/commits"),
            ("PATCH", f"git/refs/heads/{self.plan.branch}"), ("GET", "actions/runs"),
            ("POST", "actions/runs/77/approve"),
        ])
        query = dict(urllib.parse.parse_qsl(github.calls[11][1].split("?", 1)[1]))
        self.assertEqual(query, {"event": "pull_request", "branch": self.plan.branch, "head_sha": github.pull_head,
                                 "per_page": "100"})
        bodies = [body for _, _, body in github.calls]
        tree = bodies[3]
        self.assertEqual(tree["base_tree"], "2" * 40)
        self.assertEqual(sorted(entry["path"] for entry in tree["tree"]),
                         sorted(f"{self.plan.path}/{name}" for name in [*self.images, "README.md"]))
        self.assertTrue(all(entry["mode"] == "100644" for entry in tree["tree"]))
        self.assertEqual(bodies[4]["parents"], ["1" * 40])
        self.assertEqual(bodies[4]["message"], self.plan.title(SOURCE))
        self.assertEqual(bodies[5]["ref"], f"refs/heads/{self.plan.branch}")
        self.assertEqual(bodies[6]["head"], self.plan.branch)
        self.assertEqual(bodies[6]["base"], "main")
        self.assertIn(f"Part of {SOURCE}#186", bodies[6]["body"])
        readme = base64.b64decode(bodies[7]["content"]).decode()
        self.assertIn(f"https://github.com/{MEDIA}/pull/12", readme)
        first_commit = hashlib.sha1(json.dumps(bodies[4]).encode()).hexdigest()
        self.assertEqual(bodies[9]["parents"], [first_commit])
        self.assertTrue(re.match(r"test\(evidence\): ", bodies[9]["message"]))
        self.assertIs(bodies[10]["force"], False)
        self.assertEqual(bodies[10]["sha"], github.pull_head)
        self.assertIsNone(bodies[12])

    def test_existing_branch(self):
        github = FakeGitHub(answers={("POST", r".*/git/refs"): (422, {})})
        with self.assertRaisesRegex(ce.CheckError, "cannot be created"):
            pe.push(self.work, self.plan, github, SOURCE, MEDIA)
        self.assertFalse(any(path.endswith("/pulls") for _, path, _ in github.calls))

    def test_failed_pull_request_deletes_the_new_branch(self):
        github = FakeGitHub(answers={("POST", r".*/pulls"): (422, {})})
        with self.assertRaises(ce.CheckError):
            pe.push(self.work, self.plan, github, SOURCE, MEDIA)
        self.assertEqual(github.calls[-1][:2], ("DELETE", f"repos/{MEDIA}/git/refs/heads/{self.plan.branch}"))

    def test_wrong_blob_sha(self):
        github = FakeGitHub(answers={("POST", r".*/git/blobs"): (201, {"sha": "3" * 40})})
        with self.assertRaisesRegex(ce.CheckError, "another SHA"):
            pe.push(self.work, self.plan, github, SOURCE, MEDIA)

    def test_refused_upload_is_made_again(self):
        def refuse(times, status):
            answers = iter([(status, {})] * times)
            return {("POST", r".*/git/blobs"): lambda body: next(answers, None) or (
                201, {"sha": pe.git_blob_sha(base64.b64decode(body["content"]))})}

        for status in (403, 429):
            sleeps = []
            published = pe.push(self.work, self.plan, FakeGitHub(answers=refuse(pe.MAX_UPLOAD_WAITS, status)), SOURCE,
                                MEDIA, sleep=sleeps.append)
            self.assertEqual((published.number, sleeps), (12, [60] * pe.MAX_UPLOAD_WAITS))
        for times, status in ((pe.MAX_UPLOAD_WAITS + 1, 403), (1, 422)):
            github = FakeGitHub(answers=refuse(times, status))
            with self.assertRaisesRegex(ce.CheckError, f"HTTP {status}"):
                pe.push(self.work, self.plan, github, SOURCE, MEDIA, sleep=lambda _: None)
            self.assertFalse([path for method, path, _ in github.calls if path.endswith("/git/refs")])

    def test_extra_file(self):
        (self.work / "root" / self.plan.path / "notes.md").write_text("x")
        with self.assertRaisesRegex(ce.CheckError, "one README.md only"):
            pe.push(self.work, self.plan, FakeGitHub(), SOURCE, MEDIA)

    def test_pull_request_head_not_updated(self):
        github = FakeGitHub(answers={("PATCH", r".*/git/refs/heads/.*"): (200, {})})
        with self.assertRaisesRegex(ce.CheckError, "Approve and run"):
            pe.push(self.work, self.plan, github, SOURCE, MEDIA, sleep=lambda _: None, attempts=3)


class ApproveChecksTest(unittest.TestCase):
    BRANCH = f"evidence/000186-pr/2026-12-20_{RUN_ID}_e89bdb3_activities-de-pl-fr-en"
    HEAD = "c" * 40

    def approve(self, *answers, attempts=3):
        """approve_checks against a run listing that gives `answers` in turn (the last one repeats)."""
        listings = list(answers)

        def runs(_body):
            return 200, {"workflow_runs": listings.pop(0) if len(listings) > 1 else listings[0]}

        github = FakeGitHub(answers={("GET", r".*/actions/runs\?.*"): runs})
        sleeps = []
        result = pe.approve_checks(github, MEDIA, self.BRANCH, self.HEAD, sleeps.append, attempts)
        approved = [path for method, path, _ in github.calls if method == "POST"]
        return result, approved, sleeps

    def own(self, **changes):
        return checks_run(branch=self.BRANCH, head=self.HEAD, **changes)

    def test_approves_its_own_waiting_run(self):
        for waiting in ({}, {"status": "completed"}, {"status": "waiting", "conclusion": None}):
            with self.subTest(waiting=waiting):
                (ok, message), approved, _ = self.approve([self.own(**waiting)])
                self.assertEqual((ok, approved), (True, [f"repos/{MEDIA}/actions/runs/77/approve"]))
                self.assertIn("Approved Checks run 77", message)

    def test_waits_until_the_run_appears(self):
        (ok, _), approved, sleeps = self.approve([], [], [self.own()], attempts=5)
        self.assertEqual((ok, len(approved), sleeps), (True, 1, [2, 2]))

    def test_other_runs_are_never_approved(self):
        others = [
            self.own(run_id=1, head_sha="d" * 40), self.own(run_id=2, head_branch="evidence/000186-pr/other"),
            self.own(run_id=3, event="workflow_dispatch"), self.own(run_id=4, path=".github/workflows/other.yml"),
            self.own(run_id=5, head_repository={"full_name": "fork/media"}),
            self.own(run_id=6, repository={"full_name": "other/media"}),
            self.own(run_id=7, actor={"login": "someone"}), self.own(run_id=8, triggering_actor={"login": "someone"}),
        ]
        (ok, message), approved, sleeps = self.approve(others)
        self.assertEqual((ok, approved, len(sleeps)), (False, [], 2))
        self.assertIn("No pull_request run of Checks appeared", message)
        self.assertIn("Approve and run", message)
        # Next to its own waiting run, only that one is approved.
        (ok, _), approved, _ = self.approve([*others, self.own(run_id=99)])
        self.assertEqual((ok, approved), (True, [f"repos/{MEDIA}/actions/runs/99/approve"]))

    def test_run_needs_no_approval(self):
        for status in ("in_progress", "completed"):
            with self.subTest(status=status):
                (ok, message), approved, _ = self.approve([self.own(status=status, conclusion=None)])
                self.assertEqual((ok, approved), (True, []))
                self.assertIn("needs no approval", message)
        (ok, message), approved, _ = self.approve([self.own(status="queued", conclusion=None)])
        self.assertEqual((ok, approved), (False, []))
        self.assertIn("is queued", message)

    def test_failures(self):
        github = FakeGitHub(answers={("GET", r".*/actions/runs\?.*"): (403, {})})
        ok, message = pe.approve_checks(github, MEDIA, self.BRANCH, self.HEAD, lambda _: None, 3)
        self.assertEqual(ok, False)
        self.assertIn("cannot be listed (HTTP 403)", message)
        github = FakeGitHub(answers={("GET", r".*/actions/runs\?.*"): (200, {"workflow_runs": [self.own()]}),
                                     ("POST", r".*/approve"): (403, {})})
        ok, message = pe.approve_checks(github, MEDIA, self.BRANCH, self.HEAD, lambda _: None, 3)
        self.assertEqual(ok, False)
        self.assertIn("GitHub refused this job's token (GITHUB_TOKEN) the approval of Checks run 77 (HTTP 403)",
                      message)
        self.assertIn("a maintainer approves the Checks run on the pull request (\"Approve and run\"", message)
        github = FakeGitHub(answers={("GET", r".*/actions/runs\?.*"): (200, {"workflow_runs": [self.own()]}),
                                     ("POST", r".*/approve"): (500, {})})
        ok, message = pe.approve_checks(github, MEDIA, self.BRANCH, self.HEAD, lambda _: None, 3)
        self.assertEqual(ok, False)
        self.assertIn("Approving Checks run 77 answered HTTP 500", message)

    def test_push_warns_and_succeeds_when_the_checks_wait(self):
        """A run whose checks cannot be approved still succeeds: it warns, and the summary says what to do."""
        message = "GitHub refused this job's token (GITHUB_TOKEN) the approval of Checks run 77 (HTTP 403); x."
        with tempfile.TemporaryDirectory() as tmp:
            summary = pathlib.Path(tmp, "summary.md")
            env = {**CONTEXT, "PLAN": plan().to_json(), "SOURCE_REPOSITORY": SOURCE, "MEDIA_REPOSITORY": MEDIA,
                   "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_ACTIONS": "true"}
            out = io.StringIO()
            report_print = ce.Report.print
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(ce.Report, "print", lambda report: report_print(report, out)), \
                    mock.patch.object(pe, "push", return_value=pe.Published(12, False, message)):
                self.assertEqual(pe.main(["push", "--work", tmp]), 0)
            self.assertIn(f"::warning::{message}", out.getvalue())
            self.assertIn(f"https://github.com/{MEDIA}/pull/12\n\n{message}", summary.read_text())


class PrepareTest(unittest.TestCase):
    def test_prepare(self):
        images = {name: webp(seed=i) for i, name in enumerate(image_names(2))}

        class Prepared(FakeGitHub):
            def publish_run(self, media, run_id):
                assert (media, run_id) == (MEDIA, RUN_ID)

            def run_artifact(self, media, run_id):
                return {"id": 7}

            def download_artifact(self, media, artifact, destination):
                return write_zip(destination, images)

        github = Prepared(answers={
            ("GET", r".*/git/ref/heads/main"): (200, {"object": {"sha": "1" * 40}}),
            ("GET", r".*/git/commits/1{40}"): (200, {"tree": {"sha": "2" * 40}}),
            ("GET", r".*/git/trees/2{40}\?recursive=1"): (200, {"truncated": False, "tree": []}),
        })
        with tempfile.TemporaryDirectory() as tmp:
            work = pathlib.Path(tmp) / "evidence"
            pe.prepare(work, plan(), github, SOURCE, MEDIA)
            root = work / "root"
            folder = root / "evidence" / plan().top / plan().subfolder
            self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([*images, "README.md"]))
            self.assertEqual(json.loads((work / "base.json").read_text()), {"commit": "1" * 40, "tree": "2" * 40})
            report = ce.check_directory(root, ce.base_paths_from_tree(work / "base-tree.json"),
                                        ValidatorGitHub(), SOURCE, MEDIA, {RUN_ID: work / "artifact.zip"}, True,
                                        TODAY)
            self.assertEqual(report.errors, [])


class ValidatorGitHub:
    def item_kind(self, repository, number):
        return "pr"

    def repository_size_kib(self, repository):
        return 1


class CleanupTest(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 30, tzinfo=datetime.timezone.utc)
    BRANCH = f"evidence/000186-pr/2026-12-01_{RUN_ID}_e89bdb3_activities-en"

    def pull(self, number=5, **changes):
        pull = {"number": number, "state": "open", "user": {"login": "github-actions[bot]"},
                "head": {"ref": self.BRANCH, "repo": {"full_name": MEDIA}}, "base": {"ref": "main"},
                "created_at": "2026-12-16T00:00:00Z"}
        pull.update(changes)
        return pull

    def test_selection(self):
        self.assertTrue(pe.is_stale_evidence(self.pull(), MEDIA, self.NOW))
        others = [{"created_at": "2026-12-16T00:00:01Z"}, {"user": {"login": "someone"}}, {"state": "closed"},
                  {"head": {"ref": "ci/185-x", "repo": {"full_name": MEDIA}}},
                  {"head": {"ref": self.BRANCH, "repo": {"full_name": "fork/media"}}}, {"base": {"ref": "other"}},
                  {"created_at": "yesterday"}]
        for changes in others:
            with self.subTest(changes=changes):
                self.assertFalse(pe.is_stale_evidence(self.pull(**changes), MEDIA, self.NOW))

    def test_cleanup(self):
        pulls = [self.pull(5), self.pull(6, user={"login": "someone"})]
        github = FakeGitHub(answers={
            ("GET", r".*/pulls\?state=open.*page=1"): (200, pulls),
            ("POST", r".*/issues/5/comments"): (201, {}),
            ("PATCH", r".*/pulls/5"): (200, {}),
            ("DELETE", r".*/git/refs/heads/.*"): (204, {}),
        })
        self.assertEqual(pe.cleanup(github, MEDIA, self.NOW), [5])
        writes = [(method, path) for method, path, _ in github.calls if method != "GET"]
        self.assertEqual(writes, [("POST", f"repos/{MEDIA}/issues/5/comments"), ("PATCH", f"repos/{MEDIA}/pulls/5"),
                                  ("DELETE", f"repos/{MEDIA}/git/refs/heads/{self.BRANCH}")])
        self.assertIn("14 days", github.calls[1][2]["body"])

    def test_listing_fails(self):
        with self.assertRaisesRegex(ce.CheckError, "cannot be listed"):
            pe.cleanup(FakeGitHub(), MEDIA, self.NOW)


if __name__ == "__main__":
    unittest.main()
