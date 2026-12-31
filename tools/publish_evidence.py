# SPDX-FileCopyrightText: 2026 Bartłomiej Krukowski and the Saltboard contributors
# SPDX-License-Identifier: Apache-2.0

"""The steps of the Publish evidence workflow (`.github/workflows/publish-evidence.yml`) and of the stale pull request
cleanup (`.github/workflows/cleanup-evidence-prs.yml`). Python standard library only; the rules for evidence stay in
check_evidence.py, which this module uses. Commands:

- `resolve`: validates the inputs (environment variables `INPUT_<NAME>`) against their allowlists, asks the REST API
  what `number` is, resolves the commit to render to a full SHA of the source repository and writes the plan of the
  run (folder, branch, title, settings, artifact name) to `GITHUB_OUTPUT`. It runs no code of the source repository:
  its branches and tags are read from a clone that holds commits only.
- `prepare --work DIR`: downloads this run's artifact, checks every entry and writes the subfolder (the images and its
  `README.md`) below `DIR/root`, the tree of `main` for the validator and the commit that tree belongs to.
- `push --work DIR`: creates the evidence branch through the Git Data API (no checkout, no force), opens the pull
  request, adds its link to the subfolder's `README.md` and approves the `pull_request` run of the checks that the
  pull request started, which waits for approval because the bot that opened it counts as an outside contributor.
  When that fails, the job warns and a maintainer approves the run by hand.
- `cleanup`: closes the evidence pull requests left unmerged for STALE_DAYS days and deletes their branches.

`prepare` and `push` read the plan from the environment variable `PLAN` (the output of `resolve`) and validate it
again. The repositories come from `SOURCE_REPOSITORY` and `MEDIA_REPOSITORY`, the token from `GITHUB_TOKEN`; the token
goes only into the `Authorization` header of REST calls.
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import subprocess
import sys
import time
import urllib.parse
import zipfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import check_evidence as ce  # this directory is on the path only from here on

# Evidence branches: `evidence/<number folder>/<subfolder>`, named like the subfolder they add.
BRANCH_PREFIX = "evidence/"
BRANCH = re.compile(rf"{re.escape(BRANCH_PREFIX)}(?P<top>{ce.NUMBER_FOLDER.pattern})/(?P<sub>{ce.SUBFOLDER.pattern})")
# Evidence pull requests left unmerged for this many days are closed. Artifacts are kept longer (30 days), so checks
# that run again before that still find them.
STALE_DAYS = 14
# How often the upload of one file waits a minute when GitHub refuses it (create_blob).
MAX_UPLOAD_WAITS = 3
# The account that opens evidence pull requests (GITHUB_TOKEN).
BOT_LOGIN = "github-actions[bot]"
# The render workflow and the ref the Publish evidence workflow calls it at, recorded in each README.md.
RENDER_WORKFLOW = "saltboard/saltboard/.github/workflows/qa-render.yml@main"
# The required checks. A pull request that GITHUB_TOKEN opens starts a `pull_request` run of them that waits for
# approval (the repository requires approval of runs by outside contributors, and github-actions[bot] is one).
CHECKS_WORKFLOW = ".github/workflows/checks.yml"
# The statuses of a run that waits for approval; `action_required` may also show as its conclusion.
AWAITING_APPROVAL = ("action_required", "waiting")
# How a maintainer starts a waiting run by hand.
APPROVE_BY_HAND = ("a maintainer approves the Checks run on the pull request (\"Approve and run\", or \"Approve "
                   "workflows to run\" in its checks)")

# The render settings, in the order of android/docs/qa-screenshots.md.
SETTINGS_KEYS = ("screen", "data_set", "state", "app_settings", "languages", "system", "seed", "values", "scroll_to")
MAX_INPUT_LENGTH = 256
# `sets`: at most this many sets of settings in one run (one digit in the image names) and characters.
MAX_SETS = 9
MAX_SETS_LENGTH = 4096
# The longest `settings` input the render workflow takes.
MAX_SETTINGS_LENGTH = 8192
DESCRIPTION = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){0,4}")
CHOICE = re.compile(ce._WORD)
REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
PULL_HEAD_REF = re.compile(r"refs/pull/(?P<number>[1-9][0-9]{0,5})/head")
LANGUAGE = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
APP_SETTING = re.compile(r"[a-z][a-z0-9_]{0,63}=[A-Za-z0-9._-]{1,64}")
SYSTEM_VALUE = r"[A-Za-z0-9.][A-Za-z0-9.-]{0,15}"
SYSTEM_SETTING = re.compile(rf"[a-z][a-z0-9_]{{0,31}}={SYSTEM_VALUE}(?:,{SYSTEM_VALUE})*")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
# `seed`: empty, `random` (resolved to a number here, so the plan, README.md and pull request record it) or a number.
SEED = re.compile(r"random|[0-9]{1,9}")
MAX_SEED = 999_999_999
# `values`: key=value items of numbers.
VALUE = re.compile(r"[a-z][a-z0-9_]{0,31}=[0-9]{1,6}(?:\.[0-9]{1,3})?")
# `scroll_to`: positions (top, end, an offset in dp, a card key), one image each.
SCROLL_POSITION = re.compile(ce._WORD)
MAX_SCROLL_POSITION_LENGTH = 32
MAX_SCROLL_POSITIONS = 10
# The share choices of `app_settings`, by screen, in the order the render names them in an image's `_at-` part; several
# values are joined with dots, `all` is every value, and what is not chosen is not named: `share_parts` 1, `share_name`
# off, and a scene that is `default` or not given.
SHARE_CHOICES = {
    "share-image": ("share_sport", "share_parts", "share_name", "share_style", "share_format", "share_background",
                    "share_scene"),
    "share-screen": ("share_parts", "share_name", "share_style", "share_format", "share_background", "share_scene"),
}
# Why a commit was rendered: the `ref` input, or the default for the number's type and state.
REASONS = ("ref", "head", "merge", "main")


class InputError(ce.CheckError):
    """One or more inputs break their allowlist. Messages name the input, never echo its value."""


# Inputs


def validate_ref(ref: str) -> str | None:
    """The problem of a `ref` input, or None: a branch, tag or commit name, no option, no `..`, nothing a Markdown
    renderer turns into a link."""
    if not REF.fullmatch(ref):
        return "ref: letters, digits, '.', '_', '/' and '-' only, at most 200, not starting with '-', '.' or '/'"
    if ".." in ref or "//" in ref or "/." in ref or ref.endswith(("/", ".", ".lock")) or ce.LINK.search(ref):
        return "ref: not a valid branch, tag or commit name"
    return None


def _items(text: str, separators: str) -> list[str]:
    return [item for item in re.split(f"[{separators}]+", text) if item]


def validate_settings(raw: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """The render settings, stripped of surrounding blanks, and the problems of each. The values the render accepts
    are checked by the render itself (android/docs/qa-screenshots.md); this is the grammar that keeps anything else
    (backticks, `@`, `#`, `<`, `[`, line breaks, links) out of the run, the README.md and the pull request."""
    settings = {key: str(raw.get(key) or "").strip() for key in SETTINGS_KEYS}
    problems = []
    for key in SETTINGS_KEYS:
        if len(settings[key]) > MAX_INPUT_LENGTH:
            problems.append(f"{key}: at most {MAX_INPUT_LENGTH} characters")
    if problems:
        return settings, problems
    for key in ("screen", "data_set", "state"):
        if not CHOICE.fullmatch(settings[key]) or len(settings[key]) > ce.MAX_DESCRIPTION_LENGTH:
            problems.append(f"{key}: one name in lowercase a-z0-9 words joined by hyphens, as the render lists them")
    languages = settings["languages"]
    if languages != "all" and (not re.fullmatch(r"[A-Za-z0-9, -]+", languages)
                               or not all(LANGUAGE.fullmatch(tag) and tag.lower() != "all"
                                          for tag in _items(languages, ", "))
                               or not _items(languages, ", ")):
        problems.append("languages: 'all', or language tags separated by commas or spaces")
    app_settings = settings["app_settings"]
    if app_settings and (not re.fullmatch(r"[A-Za-z0-9._=, -]+", app_settings)
                         or not all(APP_SETTING.fullmatch(item) for item in _items(app_settings, ", "))):
        problems.append("app_settings: key=value items separated by commas or spaces; values of letters, digits, "
                        "'.', '_' and '-'")
    system = settings["system"]
    if system and (not re.fullmatch(r"[A-Za-z0-9._=,; -]+", system)
                   or not all(SYSTEM_SETTING.fullmatch(item) for item in _items(system, "; "))):
        problems.append("system: key=value items separated by spaces or ';', values of letters, digits, '.' "
                        "and '-', lists joined by commas")
    if settings["seed"] and not SEED.fullmatch(settings["seed"]):
        problems.append(f"seed: empty, 'random' or a number from 0 to {MAX_SEED}")
    values = settings["values"]
    if values and (not re.fullmatch(r"[a-z0-9_.=, ]+", values)
                   or not all(VALUE.fullmatch(item) for item in _items(values, ", "))):
        problems.append("values: key=value items separated by commas or spaces; keys of lowercase letters, digits and "
                        "'_', values that are numbers")
    scroll_to = settings["scroll_to"]
    if scroll_to and (not re.fullmatch(r"[a-z0-9, -]+", scroll_to) or not _items(scroll_to, ", ")
                      or not all(SCROLL_POSITION.fullmatch(item) and len(item) <= MAX_SCROLL_POSITION_LENGTH
                                 for item in _items(scroll_to, ", "))
                      or len(scroll_positions(scroll_to)) > MAX_SCROLL_POSITIONS):
        problems.append(f"scroll_to: at most {MAX_SCROLL_POSITIONS} positions separated by commas or spaces, each "
                        "top, end, an offset in dp or a card key in lowercase a-z0-9 words joined by hyphens")
    for key in SETTINGS_KEYS:
        if key not in {p.split(":")[0] for p in problems} and ce.LINK.search(settings[key]):
            problems.append(f"{key}: must not look like a link")
    return settings, problems


def _without_repeats(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("a key appears twice")
    return dict(pairs)


def read_sets(text: str, shared: dict[str, str]) -> tuple[list[dict[str, str]], list[str]]:
    """The render settings of every set of the run and their problems. `text` is the `sets` input: a JSON list of
    objects of strings, each with the settings in which a set differs from the `shared` ones, the run's other inputs.
    Without it the run has one set, the shared settings."""
    if not text.strip():
        settings, problems = validate_settings(shared)
        return [settings], problems
    try:
        given = json.loads(text, object_pairs_hook=_without_repeats) if len(text) <= MAX_SETS_LENGTH else None
    except (ValueError, RecursionError):
        given = None
    if (not isinstance(given, list) or not 1 <= len(given) <= MAX_SETS
            or not all(isinstance(item, dict) and set(item) <= set(SETTINGS_KEYS)
                       and all(isinstance(value, str) for value in item.values()) for item in given)):
        return [], [f"sets: a JSON list of 1 to {MAX_SETS} objects of strings, at most {MAX_SETS_LENGTH} characters, "
                    f"each with keys of {', '.join(SETTINGS_KEYS)} and none twice"]
    sets, problems = [], []
    for number, item in enumerate(given, 1):
        settings, found = validate_settings({**shared, **item})
        sets.append(settings)
        problems += [f"set {number}: {problem}" for problem in found]
    return sets, problems


def scroll_positions(scroll_to: str) -> list[str | None]:
    """The distinct positions of `scroll_to` as the render names its images: None for the top (no `_at-` part), `end`,
    `<n>dp` for an offset (digits are always an offset; the render refuses 0 and more than 20000), or the card key;
    an empty setting is the top only."""
    positions = []
    for item in _items(scroll_to, ", "):
        offset = re.fullmatch(r"([0-9]+)(?:dp)?", item)
        if item == "top":
            position = None
        elif offset:
            position = f"{int(offset[1])}dp"
        else:
            position = item
        if position not in positions:
            positions.append(position)
    return positions or [None]


def share_choices(settings: dict[str, str]) -> dict[str, list[str]]:
    """The values each share choice of the screen lists, for the choices given in `app_settings`; the render refuses
    a repeated key and unknown values. Empty on other screens."""
    keys = SHARE_CHOICES.get(settings["screen"], ())
    choices = {}
    for item in _items(settings["app_settings"], ", "):
        key, _, value = item.partition("=")
        if key in keys:
            choices[key] = list(dict.fromkeys(value.replace("_", "-").split(".")))
    return choices


def _optional_word(key: str, values: list[str]) -> str:
    """The pattern of `<n>-parts-` (`share_parts`) or `named-` (`share_name`), each named only when it is chosen."""
    if key == "share_name":
        named = [value for value in values if value in ("on", "all")]
        return f"(?:named-){'?' if len(values) > 1 or 'all' in values else ''}" if named else ""
    if "all" in values:
        return "(?:[2-9]-parts-)?"
    joined = [re.escape(value) for value in values if value != "1"]
    return f"(?:(?:{'|'.join(joined)})-parts-){'?' if '1' in values else ''}" if joined else ""


def at_pattern(settings: dict[str, str]) -> re.Pattern[str]:
    """What the `_at-` part of the run's images may be, "" for none: the share choices of the run, if its screen has
    any, followed by the scroll position. A choice left to the render's default or to `all` may be any word."""
    positions = scroll_positions(settings["scroll_to"])
    choices = share_choices(settings)
    if settings["screen"] != "share-image" and not choices:
        return re.compile("|".join(re.escape(position or "") for position in positions))
    words = []
    scene = "(?:)"
    for key in SHARE_CHOICES[settings["screen"]]:
        if key in ("share_parts", "share_name"):
            words.append(_optional_word(key, choices.get(key, [])))
            continue
        values = choices.get(key, ["all"])
        word = ce._WORD if "all" in values else "|".join(re.escape(value) for value in values if value != "default")
        if key != "share_scene":
            words.append(f"(?:{word})-")
        elif key in choices:
            scene = f"(?:-(?:{word})){'?' if 'default' in values else ''}" if word else "(?:)"
    scroll = "|".join(f"-{re.escape(position)}" if position else "" for position in positions)
    return re.compile(f"{''.join(words).removesuffix('-')}{scene}(?:{scroll})")


def language_tags(languages: str) -> list[str]:
    """The distinct language tags of the `languages` setting, in input order (the render ignores case)."""
    return list(dict.fromkeys(tag.lower() for tag in _items(languages, ", ")))


def image_count(settings: dict[str, str]) -> int | None:
    """How many images the settings ask for (language x font scale x window x theme x scroll position x share
    choices), or None for `all` languages or an `all` share choice, whose number only the render knows. A key not
    given renders one value; a later item replaces an earlier one."""
    choices = share_choices(settings).values()
    if settings["languages"] == "all" or any("all" in values for values in choices):
        return None
    lists = {"font_scale": 1, "screen": 1, "theme": 1}
    for item in _items(settings["system"], "; "):
        key, _, values = item.partition("=")
        if key not in lists:
            continue
        distinct = set()
        for value in values.split(","):
            if key == "font_scale":
                try:
                    distinct.add(round(float(value) * 100))
                except ValueError:
                    distinct.add(value)
            else:
                distinct.add(value.lower().removesuffix("dp"))
        lists[key] = len(distinct)
    return (len(language_tags(settings["languages"])) * lists["font_scale"] * lists["screen"] * lists["theme"]
            * len(scroll_positions(settings["scroll_to"])) * math.prod(len(values) for values in choices))


def default_description(sets: list[dict[str, str]]) -> str:
    """`<screen>-<languages>`, e.g. `activities-de-pl-fr-en`, or `<screen>-all`; of several sets their screens and
    number, e.g. `today-week-3-sets`."""
    if len(sets) > 1:
        return "-".join([*dict.fromkeys(settings["screen"] for settings in sets), str(len(sets)), "sets"])
    settings = sets[0]
    if settings["languages"] == "all":
        return f"{settings['screen']}-all"
    return "-".join([settings["screen"], *language_tags(settings["languages"])])


# The plan of a run


@dataclasses.dataclass(frozen=True)
class Plan:
    """What one run renders and where the evidence goes; everything else is derived from these values. `sets` holds
    the render settings of each set, every key of SETTINGS_KEYS in each."""

    number: int
    kind: str
    sha: str
    reason: str
    ref: str
    description: str
    date: str
    run_id: str
    sets: list[dict[str, str]]

    @property
    def top(self) -> str:
        return f"{self.number:06d}-{self.kind}"

    @property
    def subfolder(self) -> str:
        return f"{self.date}_{self.run_id}_{self.sha[:7]}_{self.description}"

    @property
    def path(self) -> str:
        return f"{ce.EVIDENCE_ROOT}/{self.top}/{self.subfolder}"

    @property
    def branch(self) -> str:
        return f"{BRANCH_PREFIX}{self.top}/{self.subfolder}"

    @property
    def artifact_name(self) -> str:
        return f"{ce.ARTIFACT_PREFIX}{self.run_id}"

    @property
    def render_settings(self) -> str:
        """The `settings` input of the render workflow. A run of one set names no `sets`, so commits older than that
        setting render too."""
        if len(self.sets) == 1:
            settings = self.sets[0]
        else:
            named = [{key: value for key, value in settings.items() if value} for settings in self.sets]
            settings = {"sets": json.dumps(named, separators=(",", ":"))}
        return json.dumps(settings, separators=(",", ":"))

    def title(self, source: str) -> str:
        return f"test(evidence): {self.description} ({source}#{self.number})"

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> Plan:
        """A plan written by `resolve`, validated again: the publish job trusts no value it did not check."""
        try:
            data = json.loads(text)
            plan = cls(**{field.name: data[field.name] for field in dataclasses.fields(cls)})
        except (json.JSONDecodeError, KeyError, TypeError) as error:
            raise ce.CheckError(f"the plan is not valid JSON of a plan: {error}") from None
        plan.validate()
        return plan

    def validate(self) -> None:
        problems = []
        if not isinstance(self.number, int) or not ce.PULL_NUMBER.fullmatch(str(self.number)):
            problems.append("number")
        if self.kind not in ("pr", "issue"):
            problems.append("kind")
        if not isinstance(self.sha, str) or not ce.FULL_SHA.fullmatch(self.sha):
            problems.append("sha")
        if self.reason not in REASONS or (self.reason == "ref") != bool(self.ref):
            problems.append("reason")
        if self.ref and validate_ref(self.ref):
            problems.append("ref")
        if (not isinstance(self.description, str) or not CHOICE.fullmatch(self.description)
                or len(self.description) > ce.MAX_DESCRIPTION_LENGTH):
            problems.append("description")
        try:
            datetime.date.fromisoformat(self.date)
        except (TypeError, ValueError):
            problems.append("date")
        if not isinstance(self.run_id, str) or not RUN_ID.fullmatch(self.run_id):
            problems.append("run_id")
        if (not isinstance(self.sets, list) or not 1 <= len(self.sets) <= MAX_SETS
                or not all(isinstance(settings, dict) and set(settings) == set(SETTINGS_KEYS)
                           and validate_settings(settings) == (settings, []) for settings in self.sets)):
            problems.append("sets")
        if not problems and not (ce.NUMBER_FOLDER.fullmatch(self.top) and ce.SUBFOLDER.fullmatch(self.subfolder)
                                 and BRANCH.fullmatch(self.branch)):
            problems.append("folder names")
        if problems:
            raise ce.CheckError(f"the plan has invalid values: {', '.join(problems)}")


# Resolve


class SourceCommits:
    """The commits of the source repository's branches and tags, from a bare clone without trees or files: nothing of
    it is checked out or run. Objects missing from it are never fetched on demand, so a commit that exists only in a
    fork (forks share the object store) is not found."""

    def __init__(self, url: str, directory: pathlib.Path) -> None:
        self.directory = directory
        self.env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
        self._git("clone", "--quiet", "--bare", "--filter=tree:0", "--", url, str(directory), in_clone=False)
        self.commits = set(self._git("rev-list", "--branches", "--tags").split())

    def _git(self, *args: str, in_clone: bool = True, check: bool = True) -> str:
        command = ["git", "-C", str(self.directory), *args] if in_clone else ["git", *args]
        result = subprocess.run(command, capture_output=True, text=True, env=self.env, check=False)
        if check and result.returncode != 0:
            raise ce.CheckError(f"git {args[0]} failed: {result.stderr.strip()}")
        return result.stdout

    def resolve(self, name: str) -> str | None:
        """The commit `name` (a branch, tag or commit, full or abbreviated) names, when a branch or tag reaches it."""
        out = self._git("rev-parse", "--verify", "--quiet", "--end-of-options", f"{name}^{{commit}}", check=False)
        sha = out.strip()
        return sha if ce.FULL_SHA.fullmatch(sha) and sha in self.commits else None


def read_inputs(env: dict[str, str]) -> tuple[dict[str, str], list[dict[str, str]], list[str]]:
    """The inputs from `INPUT_<NAME>` variables, checked against their allowlists: `number`, `ref` and `description`,
    the render settings of each set, and the problems."""
    inputs = {name: env.get(f"INPUT_{name.upper()}", "") for name in ("number", "ref", "description")}
    problems = []
    if not ce.PULL_NUMBER.fullmatch(inputs["number"]):
        problems.append("number: a pull request or issue number of the source repository, 1 to 999999")
    inputs["ref"] = inputs["ref"].strip()
    if inputs["ref"] and (problem := validate_ref(inputs["ref"])):
        problems.append(problem)
    if inputs["description"] and (not DESCRIPTION.fullmatch(inputs["description"])
                                  or len(inputs["description"]) > ce.MAX_DESCRIPTION_LENGTH):
        problems.append("description: at most 5 words in lowercase a-z0-9 joined by hyphens, at most "
                        f"{ce.MAX_DESCRIPTION_LENGTH} characters")
    shared = {key: env.get(f"INPUT_{key.upper()}", "") for key in SETTINGS_KEYS}
    sets, set_problems = read_sets(env.get("INPUT_SETS", ""), shared)
    return inputs, sets, problems + set_problems


def _open_pull(github: ce.GitHub, source: str, number: int) -> dict:
    pull = github.pull(source, number)
    if (pull.get("base") or {}).get("repo", {}).get("full_name") != source:
        raise ce.CheckError(f"{source}#{number} is not a pull request into {source}")
    return pull


def resolve_commit(
    github: ce.GitHub, commits: SourceCommits, source: str, number: int, kind: str, ref: str
) -> tuple[str, str]:
    """The full SHA to render and why (REASONS): the `ref` input when given, else the default for the number."""
    pull = _open_pull(github, source, number) if kind == "pr" else None
    if ref:
        if match := PULL_HEAD_REF.fullmatch(ref):
            other = _open_pull(github, source, int(match["number"]))
            sha = str((other.get("head") or {}).get("sha", ""))
            if other.get("state") != "open" or not ce.FULL_SHA.fullmatch(sha):
                raise ce.CheckError(f"ref: {source}#{match['number']} is not an open pull request")
            return sha, "ref"
        sha = commits.resolve(ref)
        if sha is None and pull and pull.get("state") == "open" and (pull.get("head") or {}).get("sha") == ref:
            sha = ref  # the current head of the open pull request, also from a fork
        if sha is None:
            raise ce.CheckError(f"ref: not a branch or tag of {source}, a commit reachable from one, or the head of "
                                f"the open pull request #{number}")
        return sha, "ref"
    if kind == "issue":
        sha = commits.resolve("refs/heads/main")
        if sha is None:
            raise ce.CheckError(f"{source} has no branch main")
        return sha, "main"
    if pull.get("state") == "open":
        sha = str((pull.get("head") or {}).get("sha", ""))
        if not ce.FULL_SHA.fullmatch(sha):
            raise ce.CheckError(f"{source}#{number} has no head commit")
        return sha, "head"
    if pull.get("merged_at"):
        sha = str(pull.get("merge_commit_sha") or "")
        if not ce.FULL_SHA.fullmatch(sha) or sha not in commits.commits:
            raise ce.CheckError(f"the merge commit of {source}#{number} is on no branch or tag; give a ref")
        return sha, "merge"
    raise ce.CheckError(f"{source}#{number} was closed without merging: give a ref to render")


def check_run_context(env: dict[str, str]) -> None:
    """A run publishes only from `main`, and only in its first attempt: a re-run keeps the run id, which names the
    subfolder and the artifact, so a new run is started instead."""
    if env.get("GITHUB_REF") != "refs/heads/main":
        raise ce.CheckError("Publish evidence runs only on main (Run workflow → Use workflow from: main)")
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        raise ce.CheckError("a re-run keeps the run id of the first attempt, which names the subfolder: start a new "
                            "Publish evidence run instead")


def random_seed() -> str:
    """A seed for `seed=random`: 1 to MAX_SEED."""
    return str(secrets.randbelow(MAX_SEED) + 1)


def resolve(
    env: dict[str, str], github: ce.GitHub, commits_factory, source: str, media: str, today: datetime.date,
    pick_seed=random_seed,
) -> Plan:
    """The plan of this run from its inputs. `commits_factory()` gives the SourceCommits; `pick_seed()` the number
    that replaces `seed=random`, so the render, the README.md and the pull request all name the same seed."""
    check_run_context(env)
    run_id = env.get("GITHUB_RUN_ID", "")
    if not RUN_ID.fullmatch(run_id):
        raise ce.CheckError("GITHUB_RUN_ID is not a run id")
    inputs, sets, problems = read_inputs(env)
    if problems:
        raise InputError("; ".join(problems))
    if any(settings["seed"] == "random" for settings in sets):
        seed = pick_seed()
        sets = [{**settings, "seed": seed if settings["seed"] == "random" else settings["seed"]} for settings in sets]
    description = inputs["description"] or default_description(sets)
    if not CHOICE.fullmatch(description) or len(description) > ce.MAX_DESCRIPTION_LENGTH:
        raise InputError(f"the description built from the settings is longer than "
                         f"{ce.MAX_DESCRIPTION_LENGTH} characters: give a description")
    # A set whose number of images only the render knows counts as none here; the validator counts the files.
    count = sum(image_count(settings) or 0 for settings in sets)
    if count > ce.MAX_IMAGES_PER_SUBFOLDER:
        raise InputError(f"the settings ask for {count} images; at most {ce.MAX_IMAGES_PER_SUBFOLDER} per run")

    number = int(inputs["number"])
    kind = github.item_kind(source, number)
    if kind is None:
        raise ce.CheckError(f"{source}#{number} does not exist")
    sha, reason = resolve_commit(github, commits_factory(), source, number, kind, inputs["ref"])
    plan = Plan(number, kind, sha, reason, inputs["ref"], description, today.isoformat(), run_id, sets)
    plan.validate()
    if len(plan.render_settings) > MAX_SETTINGS_LENGTH:
        raise InputError(f"the settings of all sets together are longer than {MAX_SETTINGS_LENGTH} characters")

    status, _ = github.get(f"repos/{media}/contents/{plan.path}?ref=main")
    if status != 404:
        raise ce.CheckError(f"{plan.path} already exists on main (HTTP {status}): start a new run")
    status, _ = github.get(f"repos/{media}/git/ref/heads/{plan.branch}")
    if status != 404:
        raise ce.CheckError(f"the branch {plan.branch} already exists (HTTP {status}): start a new run")
    return plan


# README.md of a subfolder and the pull request


def item_url(source: str, plan: Plan) -> str:
    return f"https://github.com/{source}/{'pull' if plan.kind == 'pr' else 'issues'}/{plan.number}"


def reason_text(plan: Plan, item: str) -> str:
    """Why the commit was rendered; `item` names the pull request or issue (a URL or `owner/repo#n`)."""
    if plan.reason == "ref":
        return f"the `ref` input `{plan.ref}`"
    if plan.reason == "head":
        return f"the head of the open pull request {item} when the run started"
    if plan.reason == "merge":
        return f"the merge commit of the pull request {item}"
    return "`main` when the run started (an issue renders `main`)"


def settings_section(plan: Plan) -> str:
    """The render settings as Markdown: one table, or a heading and a table for each set of a run of several, which
    leaves out the settings a set does not name."""
    several = len(plan.sets) > 1
    lines = ["## Render settings", ""]
    if several:
        lines += ["The file names start with the set. A setting that is not listed has the render's default.", ""]
    for number, settings in enumerate(plan.sets, 1):
        if several:
            lines += [f"### Set {number}", ""]
        lines += ["| Setting | Value |", "|---|---|"]
        lines += [f"| `{key}` | {f'`{settings[key]}`' if settings[key] else 'empty: the render default'} |"
                  for key in SETTINGS_KEYS if settings[key] or not several]
        lines.append("")
    return "\n".join(lines)


def subfolder_readme(plan: Plan, hashes: dict[str, str], source: str, media: str,
                     pull_number: int | None = None) -> str:
    """The `README.md` of the subfolder: full URLs (GitHub does not link `owner/repo#n` in files), the settings and
    the SHA-256 of every rendered image, in the format check_evidence.check_readme enforces."""
    item = item_url(source, plan)
    lines = [
        f"# Evidence: {plan.description}",
        "",
        f"- **For:** <{item}>",
        f"- **Rendered commit:** <https://github.com/{source}/commit/{plan.sha}>",
        f"- **Why this commit:** {reason_text(plan, 'above')}",
        f"- **Render workflow:** `{RENDER_WORKFLOW}`",
        f"- **Run:** <https://github.com/{media}/actions/runs/{plan.run_id}>",
    ]
    if pull_number is not None:
        lines.append(f"- **Evidence pull request:** <https://github.com/{media}/pull/{pull_number}>")
    lines += [
        f"- **Rendered on:** {plan.date} (UTC)",
        "",
        settings_section(plan),
        "## Files",
        "",
        "| File | SHA-256 |",
        "|---|---|",
        *(f"| `{name}` | `{digest}` |" for name, digest in sorted(hashes.items())),
        "",
    ]
    return "\n".join(lines)


def pull_body(plan: Plan, count: int, source: str, media: str) -> str:
    """The description of the evidence pull request: what was rendered and why, the settings and the run. It refers to
    the item with "Part of", never a closing keyword."""
    item = f"{source}#{plan.number}"
    return "\n".join([
        f"Evidence for {item}: {count} image(s) in `{plan.path}/`.",
        "",
        f"Part of {item}",
        "",
        "## Rendered",
        "",
        f"- **Commit:** {source}@{plan.sha}",
        f"- **Why this commit:** {reason_text(plan, item)}",
        f"- **Render workflow:** `{RENDER_WORKFLOW}`",
        f"- **Run:** <https://github.com/{media}/actions/runs/{plan.run_id}>",
        "",
        settings_section(plan),
        "## Review",
        "",
        ("Opened by the Publish evidence workflow, which also approves the run of the checks on this pull request; "
         "if the checks still wait for approval, a maintainer approves them here (\"Approve and run\"). Review the "
         "images (AGENTS.md, \"Who merges\" and \"Two scenarios\"):"),
        "",
        "- [ ] The images show the screen, data set, state, languages and settings above",
        ("- [ ] Synthetic data only; the attribution line (\"Data from Garmin\") is in every image of a data "
         "screen (screens without Garmin data, such as Settings, have none)"),
        "- [ ] Images that are not wanted are deleted from this pull request (never added or replaced)",
        "",
        ("A merged set is linked from comments in the source repository by its files on `main`; a set that is not "
         "wanted is closed without merging, and an earlier set gets a \"Superseded by #…\" comment when a later "
         "one replaces it."),
        "",
    ])


# GitHub writes


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def call(github: ce.GitHub, method: str, path: str, body: dict | None = None, ok: tuple[int, ...] = (200, 201)) -> dict:
    status, answer = github.send(method, path, body)
    if status not in ok:
        raise ce.CheckError(f"{method} {path.split('?')[0]} answered HTTP {status}")
    return answer


def _sha(answer: dict, what: str) -> str:
    sha = str(answer.get("sha", ""))
    if not ce.FULL_SHA.fullmatch(sha):
        raise ce.CheckError(f"the new {what} has no SHA")
    return sha


def create_blob(github: ce.GitHub, media: str, data: bytes, sleep=time.sleep) -> dict:
    """Uploads a file. A full run comes close to GitHub's limit of about 80 calls a minute that create content, and
    runs side by side share it, so a refused upload (HTTP 403 or 429) is made again after a minute, at most
    MAX_UPLOAD_WAITS times."""
    path = f"repos/{media}/git/blobs"
    body = {"content": base64.b64encode(data).decode("ascii"), "encoding": "base64"}
    for _ in range(MAX_UPLOAD_WAITS):
        status, answer = github.send("POST", path, body)
        if status == 201:
            return answer
        if status not in (403, 429):
            raise ce.CheckError(f"POST {path} answered HTTP {status}")
        print(f"GitHub refuses an upload (HTTP {status}); it is made again in a minute.")
        sleep(60)
    return call(github, "POST", path, body)


def create_tree(github: ce.GitHub, media: str, base_tree: str, files: dict[str, bytes], sleep=time.sleep) -> str:
    """Uploads each file as a blob (its SHA checked against the content) and returns a new tree on `base_tree`."""
    entries = []
    for path, data in sorted(files.items()):
        answer = create_blob(github, media, data, sleep)
        if _sha(answer, "blob") != git_blob_sha(data):
            raise ce.CheckError(f"the blob of {path} has another SHA than its content")
        entries.append({"path": path, "mode": "100644", "type": "blob", "sha": answer["sha"]})
    return _sha(call(github, "POST", f"repos/{media}/git/trees", {"base_tree": base_tree, "tree": entries}), "tree")


def create_commit(github: ce.GitHub, media: str, message: str, tree: str, parent: str) -> str:
    answer = call(github, "POST", f"repos/{media}/git/commits", {"message": message, "tree": tree, "parents": [parent]})
    return _sha(answer, "commit")


# Prepare and push


def read_artifact(path: pathlib.Path, plan: Plan) -> dict[str, bytes]:
    """The images of the run's artifact, which is untrusted: flat regular files within the size limits
    (check_evidence.artifact_hashes), named by the file-name grammar with the number of a set of the plan (none in a
    run of one set) and that set's screen, data set, state, scroll positions and share choices, some for every set, at
    most MAX_IMAGES_PER_SUBFOLDER. The validator checks every image afterwards."""
    ce.artifact_hashes(path)
    several = len(plan.sets) > 1
    sets = {str(number) if several else None: (settings, at_pattern(settings))
            for number, settings in enumerate(plan.sets, 1)}
    empty = set(sets)
    images = {}
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            match = ce.IMAGE.fullmatch(member.filename)
            if not match:
                raise ce.CheckError(f"artifact file {ce.show(member.filename)} is not named {ce.IMAGE_GRAMMAR}")
            if match["set"] not in sets:
                raise ce.CheckError(f"artifact file {ce.show(member.filename)} is not of a set of this run")
            settings, at = sets[match["set"]]
            if any(match[key] != settings[key] for key in ("screen", "data_set", "state")):
                raise ce.CheckError(f"artifact file {ce.show(member.filename)} is not of the screen, data set and "
                                    "state of this run")
            if not at.fullmatch(match["scroll"] or ""):
                raise ce.CheckError(f"artifact file {ce.show(member.filename)} is not of a scroll position or share "
                                    "choice of this run")
            images[member.filename] = archive.read(member)
            empty.discard(match["set"])
    if not images:
        raise ce.CheckError("the artifact holds no images")
    if empty:
        raise ce.CheckError(f"the artifact holds no images of set {', '.join(sorted(empty))}")
    if len(images) > ce.MAX_IMAGES_PER_SUBFOLDER:
        raise ce.CheckError(f"the artifact holds {len(images)} images; at most {ce.MAX_IMAGES_PER_SUBFOLDER} per run")
    return images


def prepare(work: pathlib.Path, plan: Plan, github: ce.GitHub, source: str, media: str) -> None:
    """Downloads and checks this run's artifact, writes the subfolder below `work/root`, the tree of `main`
    (`work/base-tree.json`) and its commit (`work/base.json`), and keeps the zip as `work/artifact.zip`."""
    github.publish_run(media, plan.run_id)
    artifact = github.run_artifact(media, plan.run_id)
    work.mkdir(parents=True, exist_ok=True)
    images = read_artifact(github.download_artifact(media, artifact, work / "artifact.zip"), plan)
    folder = work / "root" / plan.path
    folder.mkdir(parents=True)
    for name, data in images.items():
        (folder / name).write_bytes(data)
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in images.items()}
    (folder / ce.README).write_text(subfolder_readme(plan, hashes, source, media), encoding="utf-8")

    ref = call(github, "GET", f"repos/{media}/git/ref/heads/main")
    commit = str((ref.get("object") or {}).get("sha", ""))
    if not ce.FULL_SHA.fullmatch(commit):
        raise ce.CheckError("main has no commit")
    tree = _sha(call(github, "GET", f"repos/{media}/git/commits/{commit}").get("tree") or {}, "tree of main")
    base_tree = call(github, "GET", f"repos/{media}/git/trees/{tree}?recursive=1")
    (work / "base-tree.json").write_text(json.dumps(base_tree), encoding="utf-8")
    (work / "base.json").write_text(json.dumps({"commit": commit, "tree": tree}), encoding="utf-8")
    print(f"{len(images)} image(s) and README.md written for {plan.path}; main is {commit}.")


def is_own_checks_run(run: dict, media: str, branch: str, head: str) -> bool:
    """Whether `run` is the `pull_request` run of Checks for the evidence pull request this job opened: the workflow
    of this repository, on the branch it created, at the commit it pushed, started by its own token. Runs of any
    other pull request, fork pull requests included, never match, so they keep waiting for a maintainer."""
    return (
        run.get("event") == "pull_request"
        and str(run.get("path", "")).split("@")[0] == CHECKS_WORKFLOW
        and run.get("head_sha") == head
        and run.get("head_branch") == branch
        and (run.get("repository") or {}).get("full_name") == media
        and (run.get("head_repository") or {}).get("full_name") == media
        and (run.get("actor") or {}).get("login") == BOT_LOGIN
        and (run.get("triggering_actor") or {}).get("login") == BOT_LOGIN
    )


def awaits_approval(run: dict) -> bool:
    return run.get("status") in AWAITING_APPROVAL or run.get("conclusion") == "action_required"


def approve_checks(github: ce.GitHub, media: str, branch: str, head: str, sleep=time.sleep,
                   attempts: int = 30) -> tuple[bool, str]:
    """Approves the `pull_request` run of Checks at `head` of the evidence pull request on `branch`, which waits for
    approval (CHECKS_WORKFLOW), so its check runs belong to the pull request and count for the ruleset. Polls until
    the run appears; approves only runs that is_own_checks_run accepts. Returns whether the checks run and what
    happened."""
    query = urllib.parse.urlencode({"event": "pull_request", "branch": branch, "head_sha": head, "per_page": 100})
    runs: list[dict] = []
    for attempt in range(attempts):
        status, answer = github.get(f"repos/{media}/actions/runs?{query}")
        if status != 200:
            return False, f"The runs of the pull request cannot be listed (HTTP {status}); {APPROVE_BY_HAND}."
        runs = [run for run in answer.get("workflow_runs") or [] if is_own_checks_run(run, media, branch, head)]
        if any(awaits_approval(run) for run in runs):
            break
        if any(run.get("status") in ("in_progress", "completed") for run in runs):
            return True, f"Checks run {runs[0].get('id')} needs no approval."
        if attempt == attempts - 1:
            if runs:
                return False, (f"Checks run {runs[0].get('id')} is {runs[0].get('status')}, not waiting for approval; "
                               f"if it waits later, {APPROVE_BY_HAND}.")
            return False, f"No pull_request run of Checks appeared for {head}; {APPROVE_BY_HAND}."
        sleep(2)
    approved = []
    for run in runs:
        run_id = run.get("id")
        if not awaits_approval(run) or not isinstance(run_id, int):
            continue
        status, _ = github.send("POST", f"repos/{media}/actions/runs/{run_id}/approve")
        if status == 403:
            return False, (f"GitHub refused this job's token (GITHUB_TOKEN) the approval of Checks run {run_id} "
                           f"(HTTP 403); {APPROVE_BY_HAND}.")
        if status not in (201, 204):
            return False, f"Approving Checks run {run_id} answered HTTP {status}; {APPROVE_BY_HAND}."
        approved.append(str(run_id))
    return True, f"Approved Checks run {', '.join(approved)} of the evidence pull request."


@dataclasses.dataclass(frozen=True)
class Published:
    """The evidence pull request and what happened to its checks."""

    number: int
    checks_run: bool
    checks: str


def push(work: pathlib.Path, plan: Plan, github: ce.GitHub, source: str, media: str,
         sleep=time.sleep, attempts: int = 30) -> Published:
    """Creates the branch with the validated subfolder on top of the `main` commit that `prepare` read, opens the pull
    request, adds its link to README.md in a second commit (a fast-forward, never a force) and approves the Checks
    run of that head (approve_checks)."""
    base = json.loads((work / "base.json").read_text(encoding="utf-8"))
    if not all(ce.FULL_SHA.fullmatch(str(base.get(key, ""))) for key in ("commit", "tree")):
        raise ce.CheckError("base.json holds no commit and tree")
    folder = work / "root" / plan.path
    files = {f"{plan.path}/{path.name}": path.read_bytes() for path in sorted(folder.iterdir())
             if path.is_file() and not path.is_symlink()}
    images = {path: data for path, data in files.items() if ce.IMAGE.fullmatch(path.rsplit("/", 1)[1])}
    if (not images or set(files) - set(images) != {f"{plan.path}/{ce.README}"}
            or len(files) != len(list(folder.iterdir()))):
        raise ce.CheckError(f"{plan.path} must hold the images and one README.md only")

    tree = create_tree(github, media, base["tree"], files, sleep)
    commit = create_commit(github, media, plan.title(source), tree, base["commit"])
    status, _ = github.send("POST", f"repos/{media}/git/refs", {"ref": f"refs/heads/{plan.branch}", "sha": commit})
    if status != 201:
        raise ce.CheckError(f"the branch {plan.branch} cannot be created (HTTP {status}; 422: it exists)")
    print(f"Branch {plan.branch} created at {commit}.")
    try:
        pull = call(github, "POST", f"repos/{media}/pulls", {
            "title": plan.title(source), "head": plan.branch, "base": "main",
            "body": pull_body(plan, len(images), source, media),
        })
    except ce.CheckError:
        github.send("DELETE", f"repos/{media}/git/refs/heads/{plan.branch}")
        raise
    number = pull.get("number")
    if not isinstance(number, int) or not ce.PULL_NUMBER.fullmatch(str(number)):
        raise ce.CheckError("the new pull request has no number")
    print(f"Pull request #{number} opened.")

    hashes = {path.rsplit("/", 1)[1]: hashlib.sha256(data).hexdigest() for path, data in images.items()}
    readme = subfolder_readme(plan, hashes, source, media, pull_number=number).encode("utf-8")
    sub = ce.Subfolder(plan.top, plan.subfolder, plan.number, plan.kind, plan.run_id, plan.sha[:7])
    table, problems = ce.check_readme(readme, sub, source, media)
    if problems or table != hashes:
        raise ce.CheckError(f"the README.md with the pull request link is invalid: {'; '.join(problems)}")
    linked = create_tree(github, media, tree, {f"{plan.path}/{ce.README}": readme}, sleep)
    head = create_commit(github, media, "test(evidence): link the evidence pull request in README.md", linked, commit)
    call(github, "PATCH", f"repos/{media}/git/refs/heads/{plan.branch}", {"sha": head, "force": False})

    for attempt in range(attempts):
        if (github.pull(media, number).get("head") or {}).get("sha") == head:
            break
        if attempt == attempts - 1:
            raise ce.CheckError(f"the head of pull request #{number} is not {head} yet; {APPROVE_BY_HAND}")
        sleep(2)
    checks_run, checks = approve_checks(github, media, plan.branch, head, sleep, attempts)
    print(checks)
    return Published(number, checks_run, checks)


# Stale pull request cleanup


def is_stale_evidence(pull: dict, media: str, now: datetime.datetime) -> bool:
    """An open evidence pull request of the publish workflow (its bot, a branch of this repository named like an
    evidence branch, into main) opened at least STALE_DAYS days ago."""
    try:
        created = datetime.datetime.fromisoformat(str(pull.get("created_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return False
    head = pull.get("head") or {}
    return (
        pull.get("state") == "open"
        and (pull.get("user") or {}).get("login") == BOT_LOGIN
        and (head.get("repo") or {}).get("full_name") == media
        and BRANCH.fullmatch(str(head.get("ref", ""))) is not None
        and (pull.get("base") or {}).get("ref") == "main"
        and created <= now - datetime.timedelta(days=STALE_DAYS)
    )


def stale_comment(branch: str) -> str:
    return (
        f"This evidence pull request stayed unmerged for {STALE_DAYS} days, so the stale pull request cleanup closes "
        f"it and deletes its branch `{branch}` (README.md, \"How evidence gets in\"). If the evidence is still "
        "needed, start a new Publish evidence run.\n"
    )


def cleanup(github: ce.GitHub, media: str, now: datetime.datetime) -> list[int]:
    """Closes the stale evidence pull requests with a comment and deletes their branches; touches nothing else."""
    pulls = []
    for page in range(1, 51):
        status, answer = github.send("GET", f"repos/{media}/pulls?state=open&base=main&per_page=100&page={page}")
        if status != 200 or not isinstance(answer, list):
            raise ce.CheckError(f"the open pull requests cannot be listed (HTTP {status})")
        pulls += answer
        if len(answer) < 100:
            break
    closed = []
    for pull in pulls:
        if not is_stale_evidence(pull, media, now):
            continue
        number, branch = pull["number"], pull["head"]["ref"]
        call(github, "POST", f"repos/{media}/issues/{number}/comments", {"body": stale_comment(branch)})
        call(github, "PATCH", f"repos/{media}/pulls/{number}", {"state": "closed"})
        call(github, "DELETE", f"repos/{media}/git/refs/heads/{branch}", ok=(204, 422))
        print(f"Closed #{number} and deleted {branch}.")
        closed.append(number)
    print(f"{len(closed)} stale evidence pull request(s) closed.")
    return closed


# Command line


def _output(env: dict[str, str], values: dict[str, str]) -> None:
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        for key, value in values.items():
            if "\n" in value:
                raise ce.CheckError(f"output {key} holds a line break")
            out.write(f"{key}={value}\n")


def _summary(env: dict[str, str], text: str) -> None:
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("resolve", help="validate the inputs and write the plan of the run")
    for name in ("prepare", "push"):
        commands.add_parser(name).add_argument("--work", required=True, type=pathlib.Path)
    commands.add_parser("cleanup", help="close stale evidence pull requests")
    args = parser.parse_args(argv)
    env = dict(os.environ)

    try:
        source, media = ce._repositories()
        github = ce.GitHub(env.get("GITHUB_TOKEN") or None)
        if args.command == "resolve":
            work = pathlib.Path(env.get("RUNNER_TEMP", ".")) / "source-commits.git"
            plan = resolve(env, github, lambda: SourceCommits(f"https://github.com/{source}.git", work), source, media,
                           datetime.datetime.now(datetime.timezone.utc).date())
            _output(env, {"plan": plan.to_json(), "sha": plan.sha, "artifact_name": plan.artifact_name,
                          "settings": plan.render_settings})
            _summary(env, f"## Publish evidence\n\nFor {source}#{plan.number}, rendering {source}@{plan.sha} "
                          f"({reason_text(plan, f'{source}#{plan.number}')}) into `{plan.path}/`.\n\n"
                          f"{settings_section(plan)}")
            print(f"Rendering {plan.sha} for {source}#{plan.number} into {plan.path}.")
        elif args.command in ("prepare", "push"):
            check_run_context(env)
            plan = Plan.from_json(env.get("PLAN", ""))
            if plan.run_id != env.get("GITHUB_RUN_ID"):
                raise ce.CheckError("the plan belongs to another run")
            if args.command == "prepare":
                prepare(args.work, plan, github, source, media)
            else:
                published = push(args.work, plan, github, source, media)
                _summary(env, f"## Evidence pull request\n\nhttps://github.com/{media}/pull/{published.number}\n\n"
                              f"{published.checks}\n")
                if not published.checks_run:
                    ce.Report(warnings=[published.checks]).print()
        else:
            cleanup(github, media, datetime.datetime.now(datetime.timezone.utc))
    except ce.CheckError as error:
        ce.Report(errors=[str(error)]).print()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
