<!--
Title = squash-commit message, in Conventional Commits form: type(scope)!: description,
e.g. "ci: check the order of PNG chunks", "docs: describe the removal procedure".
Issues live in saltboard/saltboard: write "Part of saltboard/saltboard#<n>", never a closing keyword.
Never a link to an AI agent session (such as claude.ai/code/session_…), here or in commit messages.

This template is for repository pull requests. The publish workflow writes the description of an evidence pull
request itself (the pull request or issue, the rendered commit, the render settings, the run).

All four sections are required.
-->

## Problem

<!-- What is wrong or missing, for whom? "Part of saltboard/saltboard#<n>". -->

## Solution

<!-- What changes and why this way. Name new workflows, permissions, triggers, actions or hosts explicitly. -->

## Tests

<!-- Validator tests added or changed; linters run (AGENTS.md, "Working on the repository"); how the checks ran on
this pull request. -->

## Checklist

<!-- A ticked box means done; never tick an item that was not done. An item that does not apply to this pull
request is not a checkbox: move it into the collapsed list under the checklist with a one-line reason, and set
the count in the summary. Before the merge every item is either ticked or in that list. The pattern:

- [x] PR title follows Conventional Commits

<details><summary>Not applicable (1)</summary>

- Evidence: a repository pull request, it adds no evidence

</details>
-->

- [ ] PR title follows Conventional Commits
- [ ] One kind of pull request: a repository pull request or an evidence pull request, never both
- [ ] Evidence: synthetic data only, from the Publish evidence workflow (no hand-added images)
- [ ] Validator changes come with tests in `tools/test_check_evidence.py`
- [ ] Workflows: actions pinned to full commit SHAs, no Actions cache, no `pull_request_target` or `issue_comment`
- [ ] `security-audit` run for workflow or script changes
- [ ] `README.md` and `AGENTS.md` updated
- [ ] No link to an AI agent session
