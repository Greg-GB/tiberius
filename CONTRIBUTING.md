# Contributing

Thanks for taking a look. Tiberius is a local memory engine — the engine and
the recall path make no network calls (the two user-invoked capture commands
`distill` / `flywheel` fetch only from caller-supplied URLs —
docs/distill.md, docs/flywheel.md), and no test should make a real network
call.

Not sure whether something is a bug? Open an issue with the **Question /
support** template — usage questions and "does this work with …?" are
welcome there. Bug reports and feature requests have their own templates.

## Quickstart

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install pytest            # required
pip install "numpy>=1.26,<3"  # optional: HRR reranking (keyword mode without it)
python -m pytest -q
```

Python 3.11+ — the CI floor. The `tests-matrix` job additionally runs the
suite on 3.12–3.14; Ubuntu 24.04 only (Windows is not exercised in CI).

## Tests

- **Core** tests run anywhere with pytest alone: `python -m pytest -q`.
- **Doc links**: `python3 scripts/check_docs.py` — every relative link and
  anchor in the markdown tree must resolve (CI runs it on every push).
- **Leak scan**: `bash scripts/leak-scan.sh` (CI runs it on every push).
  Beyond private IPs and secret shapes it flags internal references (board
  ticket keys, store fact ids, board names), so keep those out of code, docs,
  and tests. Optional: `pip install pre-commit`, then `pre-commit install`
  wires the staged-files scan (`scripts/leak-scan.sh --staged`) into commits.
  A commit message is not a tracked file, so the staged scan cannot see it;
  `pre-commit install --hook-type commit-msg` adds the commit-message scan
  (`scripts/leak-scan.sh --commit-msg`) for that. A local hook cannot gate
  the pull-request body (it lives on the forge); that vector stays
  human-reviewed.
- **Provider** tests import Hermes core (`agent`, `hermes_cli`, ...) and only
  run in an environment where Hermes is installed; `tests/conftest.py` skips
  their collection outside one, so the plain command above stays green.
- **Provider tests are not part of CI** (their dependency is not available
  in public CI) — a green CI build covers `provider.py` only at import
  level: `tests/test_tiberius_provider_import.py` stubs the four Hermes
  modules provider.py imports at top level, and runs in bare environments
  too. Behavioral coverage still requires a local run in a Hermes
  environment: `python -m pytest -q` there (the `HERMES_AGENT_REPO` recipe
  is in the `tests/conftest.py` docstring).

## Quality gate (non-negotiable for retrieval changes)

Any change touching `retrieval.py`, `store.py`, or `holographic.py` must run
the golden-query eval before and after and must not regress recall:

```bash
python eval/run_eval.py            # synthetic fixture; baseline: recall@1 27/27, recall@3 27/27
```

Report the before/after numbers in the PR. If a change *is meant* to move the
numbers, say which direction and why, and update `eval/golden.json` in the
same PR.

## Architecture in one paragraph

`store.py` / `retrieval.py` / `holographic.py` are the harness-agnostic core
(stdlib + optional numpy). `provider.py` is the in-process Hermes adapter,
`cli.py` the generic JSON entrypoint, `opencode/` a native OpenCode V2
plugin that shells out to the CLI locally, and `pi/` a native Pi extension
that does the same (plus per-run system-prompt section injection and native
skill indexing). Keep the core free of harness
imports — that decoupling is the point of the repo. Note: fact vectors are
lossy HRR *bundles*; composition happens in the SQL entity graph, HRR only
ranks within the composed set. Don't "fix" retrieval by unbinding from a
bundle.

## Commits

Conventional-ish, imperative subject, body explaining the why. Normal
commits — this repo has no `Co-authored-by:` trailer convention.

## Branches and releases

- `main` is the trunk; short-lived feature branches per PR. No long-lived
  dev branch — this is a solo-maintained repo, not a release train.
- `main` is protected by the `protect-main` ruleset: changes land via PR
  with a green `tests` check. The owner can bypass the ruleset by default;
  that is the approval gate.
- Releases are `vX.Y.Z` tags cut from `main` (semver: fix = patch, new
  command/adapter = minor, DB schema change = major). Pushing the tag
  auto-publishes the GitHub Release with commit-generated notes
  (`.github/workflows/release.yml`) — no UI clicks. Release notes act as
  the changelog; there is no separate CHANGELOG file.
- Bump the version in **all** places together at release time — one semantic
  version across nine spots: `pyproject.toml` (the single source of truth),
  `plugin.yaml`, `package.json` (root pi manifest), `opencode/package.json`,
  `pi/package.json`, both npm lockfiles (two spots each: the top-level
  `version` and the `packages."."` entry), the README's pi install pin
  (`git:github.com/Greg-GB/tiberius@vX.Y.Z`), and docs/pi.md's install pin. Run
  `python3 scripts/bump_version.py X.Y.Z`: it verifies all nine files agree
  with pyproject.toml (aborts on drift), rewrites them, and re-verifies —
  lockfile dependency entries sit deeper in the indent and are structurally
  unreachable. The release workflow only guards tag ↔ `pyproject.toml`; the
  script covers the rest — and its verify-only mode (`python3
  scripts/bump_version.py --check`) is what the tests workflow runs on every
  PR, so drift can't land on main.
- A release PR is **not** version-bump-only. In the same commit it also
  lands:
  - the feature design doc's `Status:` line, flipped from `unreleased` to
    `shipped — vX.Y.Z (YYYY-MM-DD)`;
  - the doc refresh: tool count and tool lists in `docs/tools.md` and the
    harness docs, the runtime-verified lines in `docs/opencode.md` /
    `docs/pi.md`, a CLI example line in `docs/cli.md` for any new
    subcommand, the feature matrix in `README.md`, and the
    "What's changed vs upstream" bullet in `docs/upstream-changes.md`;
  - the `ARCHITECTURE.md` refresh: provider action list, CLI command list,
    runtime-verification clause;
  - the `skills/tiberius-usage/SKILL.md` refresh: description and a usage
    bullet for any new tool.

  Doc staleness is not CI-catchable — this checklist is the gate. v0.6.1
  (#40) was a version-bump-only release and all four items above had to be
  backfilled in a post-release docs PR (#41).

## Adding a new harness

Add an adapter, don't fork the core: one file (or small dir) that talks to
`cli.py` (or imports the core directly if the harness is Python), plus a
`docs/<harness>.md` setup guide and a short install block in the README. The
golden eval applies to the core, not the adapter.
