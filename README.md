# Saltboard QA media

Verified QA screenshot evidence for **[saltboard/saltboard](https://github.com/saltboard/saltboard)**, the
open-source Android app that shows a person's own Garmin data. Every image here is rendered by the app's QA
screenshots job from **synthetic data only** and belongs to one pull request or issue of `saltboard/saltboard`.
Images are reviewed in a pull request before they land on `main`; hand-added images are refused.

**Unofficial, not affiliated with Garmin.** Saltboard is an independent project. It is not affiliated with,
endorsed by or sponsored by Garmin. Garmin and other Garmin marks are trademarks of Garmin Ltd. or its
subsidiaries; the screenshots use these names only to say where data would come from ("Data from Garmin") and
show no Garmin logo.

**No real maps.** The maps in these images are stand-ins drawn by the QA screenshots job. They hold no data from
OpenStreetMap, OpenMapTiles or OpenFreeMap, also where an image shows their credit as the app does over its real
maps. The places and tracks are made up.

What this repository is not:

- not a place for real health data, real activities or anyone's own screenshots: everything shown is made up;
- not an image host for other uses: a consumer such as the project website **copies** the images it needs from
  `main` into its own place instead of linking them;
- not where issues are tracked: issues and the app's code live in `saltboard/saltboard`.

Rules for people and AI agents working here, including example runs and the removal procedure, are in
[AGENTS.md](AGENTS.md).

## Folder structure

```text
evidence/
  000182-pr/
    2026-12-13_49100000001_5b7a7c0_today-en-ar/
      README.md
      today_typical-day_loaded_ar_fs200_360x800_dark.webp
    2026-12-13_49100000002_5b7a7c0_settings-cjk-ar-id/
      README.md
      …
  000183-issue/
    2026-12-20_49200000003_a1b2c3d_rings-200/
      …
```

- **`evidence/`**: the one top-level folder that holds all evidence, so the repository root keeps only the
  repository's own files. Everything in it is evidence, and evidence lives nowhere else.
- **Number folder** `NNNNNN-pr` or `NNNNNN-issue` in `evidence/`: the number of the pull request or issue in
  `saltboard/saltboard`, zero-padded to six digits so folders sort by number, and its type, which the checks
  compare with the REST API. One number folder per number; it never has a description, so it never needs a new
  name.
- **Subfolder** `YYYY-MM-DD_<run id>_<sha7>_<description>`, one per run of the publish workflow: the render
  date, the GitHub Actions run id (unique, so subfolders never collide; it also gives the link to the run), the
  first 7 characters of the rendered commit, and a short description in lowercase `a-z0-9` words joined by
  hyphens.
- **Images** named by the render job: `<screen>_<data set>_<state>_<language>_fs<font>_<W>x<H>_<theme>.webp`, and
  `…_<theme>_at-<position>.webp` for a scroll position other than the top (`_at-weight`, `_at-end`, `_at-1800dp`).
  The share choices of `share-image` and `share-screen` stand there too, before a scroll position, and a
  `share-image` has the image's own size in px as `<W>x<H>`
  (`share-image_typical-day_loaded_en_fs100_1080x1920_light_at-run-night-story-map.webp`).
  A set of settings renders one screen, data set and state; the other parts vary. A run can render several sets
  ([AGENTS.md](AGENTS.md#several-sets-in-one-run)); then every name starts with the number of its set
  (`set2_week_typical-day_loaded_en_fs100_411x914_light.webp`), so names stay unique and sort by set, also when two sets
  differ only in settings that a name does not show.
- **`README.md`** in every subfolder, written by the publish workflow. It records what the file names do not, with
  full URLs (GitHub does not link `owner/repo#n` references in files): the pull request or issue, the rendered
  commit and why it was chosen, the render settings (a table for each set), the run, the evidence pull request, and a
  table with the SHA-256 of every rendered image:

  ```markdown
  | File | SHA-256 |
  |---|---|
  | `today_typical-day_loaded_ar_fs200_360x800_dark.webp` | `<64 hex digits>` |
  ```

  Every image in the subfolder must be in that table with the same hash: reviewers may delete images from an
  evidence pull request, never add them.

Evidence is never changed or renamed, and everything merged is kept: links keep working.

## How evidence gets in

The workflow [**Publish evidence**](.github/workflows/publish-evidence.yml) brings evidence in:

1. **A run is started here** on `main`, never from `saltboard/saltboard`: **Actions → Publish evidence → Run
   workflow**, with the pull request or issue number and the render settings
   ([AGENTS.md](AGENTS.md#running-publish-evidence)). Its job **Resolve** validates the inputs, resolves the commit
   to render to a full SHA of `saltboard/saltboard`, plans the subfolder and finds the
   [dependency store](#dependency-store). **Render** renders that commit
   through the callable render workflow of `saltboard/saltboard`, without any token, and uploads the images as an
   artifact of the run, kept 30 days. **Publish** never runs any of the rendered code: it takes only that artifact,
   checks it, writes the subfolder with its `README.md` and validates everything with the same validator as the
   checks before it pushes anything. A run is never re-run: its run id names the subfolder, so a new run is
   started instead.
2. **A pull request opens** from a new branch `evidence/<number folder>/<subfolder>`, named like the subfolder it
   adds and made of two commits: the images with the subfolder's `README.md`, then that `README.md` with the link
   to the pull request. Its title is
   `test(evidence): <description> (saltboard/saltboard#<number>)` and its description names the pull request or
   issue, the rendered commit, the render settings and the run. The pull request starts a run of the
   [checks](#checks) that waits for approval, because the workflow's token (`github-actions[bot]`) counts as an
   outside contributor; the workflow approves exactly that run. If it cannot, it warns and a maintainer clicks
   **Approve and run** on the pull request.
3. **Review.** The images are checked in that pull request; unwanted images are deleted from it before merging.
4. **Squash merge** puts the chosen images on `main` in one commit. Closing without merging discards them.
5. **Links** from comments in `saltboard/saltboard` always point to files on **`main`** of this repository, added
   only after the merge. Links to branches break when the branch is deleted.

Evidence pull requests that stay unmerged for **14 days** are closed with a comment, and their branches deleted,
by the daily [stale pull request cleanup](.github/workflows/cleanup-evidence-prs.yml). It touches only open pull
requests that the workflow opened from an `evidence/` branch.

### Dependency store

A render needs about 1 GB of Gradle dependencies. Maven Central refuses runners that ask too often (HTTP 429), and
the render then fails although nothing is wrong with the code. So the workflow
[**Dependency store**](.github/workflows/dependency-store.yml) downloads them every third day, or when it is started by
hand, and keeps them for 30 days as an artifact of its run. It renders one screen of `main` of `saltboard/saltboard`
from an empty machine, never a pull request. A scheduled run stops early while the store for the current dependencies
lasts another week; a run started by hand always makes a new one. When it fails, the previous store stays in use.

**Resolve** finds the store with [`tools/dependency_store.py`](tools/dependency_store.py): the one made for the
dependency checksums of the commit to render, else the newest. It takes only the single store artifact of a run that is
trusted: a successful run of that workflow, of this repository and not a fork, started by its schedule or by hand on
`main`, at a commit of `main`; the artifact must have been uploaded while the run went on. **Render** gets the
artifact's id and digest and checks the content before any rendered code runs; how, and what remains to trust, is
described in the
[render's documentation](https://github.com/saltboard/saltboard/blob/main/android/docs/qa-screenshots.md#dependency-store).
Without a store a render downloads everything itself, with a warning in its run.

After a dependency change in `saltboard/saltboard`, renders use the newest store and download only what changed; a run
started by hand (**Actions → Dependency store → Run workflow**) brings the store up to date at once. The same goes for
a change to what a render downloads: the name of a store shows only the dependency checksums, so without that run the
store keeps files that no render needs until it is renewed.

### Two scenarios

- **After a merge** (for example the items of a QA issue): the evidence records how `main` looks, **bugs
  included**. The review checks that the evidence is trustworthy, not that the app is right: images that show a
  bug are merged, the bug is described in the pull request or issue, and a new issue links them. An evidence pull
  request is closed without merging only when the render itself is wrong (wrong settings or screen, a failed
  job); a new run follows.
- **During an issue, before its pull request is merged**: runs follow commits until the result is right. Only
  the final set is merged and linked; earlier evidence pull requests are closed with "Superseded by #…" (not
  automatically, because one number can have several open evidence pull requests for different screens). For a
  bug fix, the set that shows the bug may be merged next to the final one (before and after). Forgotten pull
  requests are closed by the stale pull request cleanup.

## Checks

The workflow [`checks.yml`](.github/workflows/checks.yml) runs on every pull request (`pull_request`), with no
path filters. Its jobs are the required checks of ruleset `main`, which names them by job name. They also run when
a merged or closed pull request is edited, and give the same result as before: the checks compare the pull
request's base and head commits, and fetch them by SHA when the checkout lacks them (after the merge the head is on
no branch). The check of an evidence pull request also downloads its run's artifact again, so after 30 days it
fails with "expired".

| Check | What it does |
|---|---|
| **Evidence structure** | Tells the two kinds of pull requests apart and validates evidence with [`tools/check_evidence.py`](tools/check_evidence.py) |
| **PR title and commits** | The PR title and every commit follow Conventional Commits (a copy of the check of `saltboard/saltboard`) |
| **Validator tests** | The unit tests of the validator and the other tools |
| **No Actions cache** | No workflow or action of this repository uses an Actions cache |

**Two kinds of pull requests**, never mixed in one:

- an **evidence pull request** only adds files in new subfolders in `evidence/`. The check validates the
  folder and file names, one number folder per number and its type in `saltboard/saltboard`, one subfolder per
  run, one `README.md` per subfolder and nothing else, each image ([Image format](#image-format)), the hashes in the subfolder's `README.md` and that its table
  equals the artifact of the run, the limits and the size budget. The check downloads that artifact only from a
  run of this repository's Publish evidence workflow started on `main`, at a commit of `main`; artifacts are kept
  30 days, so an evidence pull request is merged within that time (the stale pull request cleanup closes it after
  14 days). Evidence already on `main` is never changed;
- a **repository pull request** changes anything else (workflows, the validator, `README.md`, …) and is merged by
  a maintainer after review. The structure check passes it at once. Deleting evidence from `main` (the removal
  procedure in [AGENTS.md](AGENTS.md#removing-evidence)) is a repository pull request too. A pull request that
  adds files in `evidence/` and changes anything else, such as a number folder outside `evidence/`, mixes both
  kinds and fails.

### Limits

| Limit | Value |
|---|---|
| Images per run (subfolder), all sets together | 70 |
| Sets of settings per run | 9 |
| Length of an image name | 200 characters |
| Size of one file | 2 MiB (2,097,152 bytes) |
| Size of one pull request's evidence | 32 MiB (33,554,432 bytes) |
| Size of a subfolder `README.md` | 64 KiB |

Why 70 images: the run pushes each one with a REST call of its own, and GitHub
[allows about 80 calls a minute that create content](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api);
when it refuses an upload, for example because runs go side by side, the run waits a minute and tries again. 70 images
render in a few minutes and one person can still review them set by set. 32 MiB holds 70 images of about 450 KB, more than twice
the size that nine in ten WebP images stay under. The limits only shape a run: the repository grows by the same images whether
one run or seven bring them in.

### Image format

New evidence is **lossless WebP**, at the render's native size and without metadata: every pixel has exactly the colour
the app drew, so colours and contrast can be measured on it, and identical renders are byte-identical. The render
encodes the images and reads each one back before it uploads it. **Older evidence is PNG and stays PNG**: evidence on
`main` is never changed or converted, so links and hashes stay valid.

The check accepts new images only as `.webp`: one still lossless image and nothing else, a RIFF header and a single `VP8L`
chunk with the right sizes, at most 9,600 px on a side and 256 MiB when decoded. Metadata (EXIF, XMP, a colour profile),
animation and lossy images need other chunks and are refused. The pixels are not decoded, because Python's standard
library cannot, so a broken bitstream, or bytes hidden after its end inside the chunk, passes. The comparison in the
render finds a faulty encoder, but not rendered code that tampers with the job: against that stands reading the diff of a
fork's pull request before the run ([AGENTS.md](AGENTS.md#running-publish-evidence)) and looking at the images in the
review.

### Size budget

Everything merged stays in the history, so the repository only grows. The structure check reads its size from
the REST API: from **1536 MiB** it warns, from **2048 MiB** it refuses new evidence. That is the signal to start a
new media repository.

## Licence

[Apache-2.0](LICENSE), as `saltboard/saltboard`, for the files and the images. Licence information follows
[REUSE](https://reuse.software): SPDX headers in files that can hold a comment, [`REUSE.toml`](REUSE.toml) for the
others, including everything in `evidence/`.
