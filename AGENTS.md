# Saltboard QA media — rules for contributors and AI agents

These rules apply to people and to every AI coding agent (Claude Code, Codex, Copilot, Gemini and others) working
in `saltboard/saltboard-qa-media`. `CLAUDE.md` only imports this file. What this repository holds, its folder
structure and its checks are in [README.md](README.md); for everything not covered here, the rules of the main
repository apply: [saltboard/saltboard `AGENTS.md`](https://github.com/saltboard/saltboard/blob/main/AGENTS.md).

## Content

- **Synthetic images only**, rendered by the QA screenshots job from the app's synthetic data sets. Never real
  health data, real activities, tracks or ids, and never the owner's own screenshots or any image made outside the
  job. Hand-added images are refused: an image must be listed with its SHA-256 in its subfolder's `README.md`,
  which the publish workflow writes from its own run's render.
- **Only the folder structure** of [README.md](README.md#folder-structure): all evidence in `evidence/`, one
  number folder per number, one subfolder per run, one `README.md` per subfolder, images named by the render job:
  lossless WebP, and PNG in older evidence ([README.md](README.md#image-format)).
  Evidence on `main` is never changed or renamed, only deleted by the removal procedure below.
- Images keep the attribution line the screen shows ("Data from Garmin"); never crop it out.

## Workflow

- **Pull requests only**, never direct pushes to `main`. Issues are tracked in `saltboard/saltboard` (Issues are
  off here); a repository pull request names its issue there as `saltboard/saltboard#<n>`, with "Part of" and
  never a closing keyword, which would close the issue in the main repository.
- **Pull request description**: a repository pull request follows
  [`.github/PULL_REQUEST_TEMPLATE.md`](.github/PULL_REQUEST_TEMPLATE.md) (Problem, Solution, Tests, Checklist; a
  ticked box means done, items that do not apply go into the collapsed "Not applicable" list). The publish
  workflow writes the description of an evidence pull request itself.
- **Two kinds of pull requests**, never mixed ([README.md](README.md#checks)): evidence pull requests (only new
  evidence) and repository pull requests (anything else).
- **Review before merge, squash merge only**: the squash commit title is the PR title, the message is empty.
- **Conventional Commits** for every commit and PR title, checked by "PR title and commits". Evidence pull requests
  are titled `test(evidence): <description> (saltboard/saltboard#<number>)`; repository pull requests use the
  type that fits (`ci:`, `docs:`, `fix:`, …).
- **English** for everything: files, commits, pull requests, comments.
- **No AI session links**: never add a link to an AI agent session (such as `claude.ai/code/session_…` or another
  agent's equivalent) to commits, trailers, PR titles or descriptions, comments or files. A generic attribution
  line without a link to a session is fine.
- Comments and docs explain what and why in the present tense, never the history.

### Who merges

The rule is the same for people and AI agents:

- an agent reviews the evidence pull request it caused (synthetic data, folder structure, the images show what
  they must show) and squash merges it **if the account it acts for has merge rights** here; otherwise it leaves
  the pull request for a maintainer and says so in the pull request or issue it works on;
- repository pull requests and pull requests that the publish workflow did not open (for example from outside
  contributors) are always merged by a maintainer, after a review like the main repository's (`pr-review`
  approach; `security-audit` for any workflow or script change).

Only people with write access can start **Publish evidence**. Outside contributors keep their screenshots as an
artifact or a branch of their fork until a maintainer publishes evidence for them.

## Running Publish evidence

**Actions → Publish evidence → Run workflow** on `main` (a run from another branch is refused), or the REST API.
The inputs:

- **`number`** (required): the pull request or issue of `saltboard/saltboard` the evidence belongs to. It decides
  the number folder in `evidence/`.
- **`ref`** (optional): a branch, tag or commit of `saltboard/saltboard` to render, resolved to a full commit SHA
  at the start. Empty: an open pull request renders its head, a merged one its merge commit, an issue `main`; a
  pull request closed without merging needs a `ref`. A given `ref` always wins.
- **`description`** (optional): at most 5 words in lowercase `a-z0-9` joined by hyphens; it names the subfolder
  and the PR title. Empty: built from the screen and languages, or from the screens and number of the sets.
- **Render settings**: `screen`, `data_set`, `state`, `app_settings`, `languages`, `system`, `seed`, `values`,
  `scroll_to`. Their values are described in one place only, the main repository's
  [`android/docs/qa-screenshots.md`](https://github.com/saltboard/saltboard/blob/main/android/docs/qa-screenshots.md).
  This workflow only checks their grammar; `seed=random` is replaced here by the number it picks, so the subfolder
  `README.md` and the pull request record the seed that rendered the images.
- **`sets`** (optional): several sets of render settings in one run ([below](#several-sets-in-one-run)).

Each run opens one evidence pull request; its description states what was rendered and why. A failed run is not
re-run: its run id names the subfolder, so a new run is started instead. A run renders at most 70 images, all
sets together: more are refused before rendering when the inputs give the count (each `scroll_to` position and each
combination of share choices multiplies it: every language, font scale, window and theme is rendered once per position
and choice), and with `languages=all` or a share choice `all`, whose count only the render knows, by the validator
before anything is pushed.

**Fork pull requests.** Rendering a pull request runs its code. Before starting a run for a pull request from a
fork, read its diff, as with "Approve and run".

**Checks on the evidence pull request.** The evidence pull request starts a run of the checks that waits for
approval, because `github-actions[bot]` counts as an outside contributor; the publish job approves exactly that run
and reports it in the run summary. If the job warns that it could not, or the checks of the evidence pull request
still wait, a maintainer opens the evidence pull request and clicks **Approve and run** (**Approve workflows to
run**). It adds only images and a `README.md`, so the code that runs is the checks of `main`.

### Several sets in one run

Most of a run's time goes into preparing the build, whatever it renders. So everything a pull request needs goes into as
few runs as the limit allows: `sets` is a JSON list of 1 to 9 objects of strings, each with the render settings in which
a set differs from the run's other inputs. `""` is the render's default, except for `screen`, `data_set`, `state` and
`languages`, which always need a value. Today in two themes, Week in English and Arabic, and the skeletons of Today:

```sh
gh api -X POST repos/saltboard/saltboard-qa-media/actions/workflows/publish-evidence.yml/dispatches \
  -f ref=main -f 'inputs[number]=<pull request>' -f 'inputs[languages]=en' -f 'inputs[description]=today-week' \
  -f 'inputs[sets]=[{"system":"theme=light,dark"},{"screen":"week","languages":"en, ar"},{"state":"loading"}]'
```

The images of set 2 are named `set2_…`, and the subfolder's `README.md` and the pull request list the settings of every
set. A set that fails fails the whole run, whose log names it. A commit older than `sets` refuses a run of several sets
and renders a run of one.

### Example runs

A check after a merge: how the merged pull request #186 looks, from its merge commit (`ref` empty), in four
languages. The description defaults to `activities-de-pl-fr-en`.

```sh
gh api -X POST repos/saltboard/saltboard-qa-media/actions/workflows/publish-evidence.yml/dispatches \
  -f ref=main -f 'inputs[number]=186' -f 'inputs[screen]=activities' -f 'inputs[languages]=de, pl, fr, en'
```

Iterations during a pull request: the same run after each push to an open pull request renders its new head.
When the result is right, the last evidence pull request is merged and linked, and the earlier ones are closed
with "Superseded by #…".

```sh
gh api -X POST repos/saltboard/saltboard-qa-media/actions/workflows/publish-evidence.yml/dispatches \
  -f ref=main -f 'inputs[number]=<pull request>' -f 'inputs[screen]=week' -f 'inputs[languages]=en, ar' \
  -f 'inputs[description]=week-sleep-card'
```

Arabic at 200 % font, light and dark, on a small window:

```sh
gh api -X POST repos/saltboard/saltboard-qa-media/actions/workflows/publish-evidence.yml/dispatches \
  -f ref=main -f 'inputs[number]=182' -f 'inputs[screen]=today' -f 'inputs[languages]=ar' \
  -f 'inputs[system]=font_scale=2.0 screen=360x800 theme=light,dark' -f 'inputs[description]=today-ar-200'
```

A share image: a run in three styles, as Story and Post (six images). The share choices go into `app_settings`; the
values are in the main repository's
[`android/docs/qa-screenshots.md`](https://github.com/saltboard/saltboard/blob/main/android/docs/qa-screenshots.md)
("Share image"). The map in these images is a stand-in: the real basemap is checked on a phone.

```sh
gh api -X POST repos/saltboard/saltboard-qa-media/actions/workflows/publish-evidence.yml/dispatches \
  -f ref=main -f 'inputs[number]=<pull request>' -f 'inputs[screen]=share-image' -f 'inputs[languages]=en' \
  -f 'inputs[app_settings]=share_sport=run, share_style=sunset.night.lagoon, share_format=all' \
  -f 'inputs[description]=share-run-styles'
```

Images for the website, for its issue in the main repository (an issue renders `main`). After the merge, the
website copies the images into its own place; it never links them here.

```sh
gh api -X POST repos/saltboard/saltboard-qa-media/actions/workflows/publish-evidence.yml/dispatches \
  -f ref=main -f 'inputs[number]=<issue>' -f 'inputs[screen]=today' -f 'inputs[languages]=en' \
  -f 'inputs[system]=theme=light,dark' -f 'inputs[description]=website-today'
```

### Two scenarios

The details are in [README.md](README.md#two-scenarios); what they mean for a review:

- **After a merge** the evidence records how `main` looks, bugs included. Review whether the evidence is
  trustworthy, not whether the app is right: images that show a bug are merged, the bug is described in the pull
  request or issue, and a new issue links them. Close an evidence pull request without merging only when the
  render itself is wrong (wrong settings or screen, a failed job), and start a new run.
- **During an issue, before its pull request is merged**, run as often as needed. Merge only the final set (for a
  bug fix, optionally also the set that shows the bug), link only that one, and close the earlier evidence pull
  requests with "Superseded by #…".

Closing an evidence pull request by hand also deletes its branch (**Delete branch** on the pull request). Evidence
pull requests left unmerged for 14 days are closed by the stale pull request cleanup, which deletes their branches.

### Linking evidence

Comments in `saltboard/saltboard` link only to files on `main` of this repository, after the merge, for example
`https://github.com/saltboard/saltboard-qa-media/blob/main/evidence/000186-pr/<subfolder>/<file>.webp`. Never link a
branch.

## Removing evidence

If an image must go (for example it shows something it must not):

1. **A pull request that deletes the file** at once. It is a repository pull request: the structure check lets a
   pull request through that only deletes evidence, and a maintainer merges it.
2. **For real personal data**, the history is rewritten too: the owner temporarily disables ruleset `main`, runs
   `git filter-repo --sensitive-data-removal`, force-pushes, re-enables the ruleset and verifies it through the
   REST API (`GET /repos/saltboard/saltboard-qa-media/rulesets/<id>`).
3. The owner asks GitHub Support to clear pull request refs and cached views.
4. The owner asks the owners of forks to delete their copies.

A leak is reported privately as the main repository's
[`SECURITY.md`](https://github.com/saltboard/saltboard/blob/main/SECURITY.md) describes, never in a public issue,
and the tracking issue never quotes the data.

## Security

- **No secrets.** The workflows use only this repository's `GITHUB_TOKEN`, read-only by default; each job asks
  for the least it needs, and nothing here gets write access to another repository.
- **Triggers:** no `pull_request_target` and no `issue_comment`, in any workflow. Checks run on `pull_request`
  only, with a read-only token.
- **The publish job never runs code of `saltboard/saltboard`.** Rendering runs in its own read-only job through
  the main repository's callable render workflow; the publish job uses only the validated inputs and its own
  run's artifact, which it treats as untrusted and validates with this repository's `tools/check_evidence.py`
  before pushing anything. It never decodes an image
  ([README.md](README.md#image-format)).
  Pushing is publishing: a closed pull request keeps its images reachable, so every check comes first.
- **No Actions cache in any workflow** (no `actions/cache`, no `cache` on a setup action, `setup-gradle` only
  with `cache-disabled: true`): rendered code from a fork could poison it. The "No Actions cache" check enforces
  this. Downloads are kept between runs only in the dependency store, an artifact.
- **The dependency store** ([README.md](README.md#dependency-store)) is trusted because of the run that made it, so
  `.github/workflows/dependency-store.yml` renders only a commit on `main` of `saltboard/saltboard`, never a pull
  request, and never starts from an earlier store. Renders take it only by the artifact id and digest that
  `tools/dependency_store.py` found; its provenance checks are never loosened to make a render faster.
- **Actions** are pinned to full commit SHAs, with `persist-credentials: false` on every checkout. The render
  workflow of `saltboard/saltboard` is called at `@main`, because its contract only grows. The actions it uses that
  GitHub does not make (`gradle/actions/setup-gradle`) are allowed by full SHA in this repository's Actions
  settings; when `saltboard/saltboard` changes such a SHA, the owner allows the new one here first.
- **The publish job takes only its own run's artifact**, and the structure check only an artifact of a run of this
  repository's Publish evidence workflow started on `main`, at a commit of `main`. Both download it through the REST
  API, without sending the token to the storage address the API redirects to.
- **Inputs** reach `run:` steps only through `env:`, never through `${{ }}`, and are validated against an
  allowlist; titles, descriptions and comments are built in Python and sent as JSON bodies of REST calls, never
  through the shell or `eval`.
- **A pull request can change the checks themselves**, so a repository pull request that touches workflows or
  `tools/` is merged only after a maintainer has reviewed it.
- **No workflow approves pull requests.** The publish job approves one workflow run: the waiting `pull_request`
  run of the checks on the evidence pull request it has just opened (`actions: write`), matched by its branch, head
  commit, workflow and `github-actions[bot]`. Runs of any other pull request, fork pull requests of outside
  contributors included, keep waiting for a maintainer.

## Working on the repository

Before a repository pull request, run from the repository root:

| Check | Command |
|---|---|
| Validator tests | `python3 -m unittest discover --start-directory tools --top-level-directory tools` |
| No Actions cache | `python3 tools/check_evidence.py workflows` |
| Workflows | `actionlint` and `zizmor .github/workflows` |
| YAML | `yamllint --strict .` |
| Markdown | `npx markdownlint-cli2 "**/*.md"` |
| Licence headers | `reuse lint` |

The validator uses the Python standard library only; its fixtures are generated in the tests. Every new file
gets the SPDX header or is covered by `REUSE.toml`. The year is the year the file is created (UTC), a single year
and never a range, and it never changes when the file is edited, moved or copied.
