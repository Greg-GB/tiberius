# Agent instructions

You are working on Tiberius, a local SQLite memory engine. Read `CONTRIBUTING.md`
first, then `ARCHITECTURE.md` (how each module works and the invariants behind
the rules below). The invariants that actually matter:

1. **Golden eval is the gate.** Any change to `store.py`, `retrieval.py`, or
   `holographic.py` must run `python eval/run_eval.py` before and after and
   must not regress recall (fixture baseline: 27/27 @1, 27/27 @3). If a change is
   meant to move the numbers, update the PR with before/after and, if the
   change is intentional, update `eval/golden.json` in the same commit.
   Retrieval experiments (adopted or rejected) are recorded in
   `eval/EXPERIMENTS.md`; the non-gating gap baselines live in
   `eval/known_gaps.json`.
2. **Core stays harness-free.** `store.py` / `retrieval.py` / `holographic.py`
   must import nothing from any agent framework. Hermes-specific code lives
   in `provider.py`; everything else goes through `cli.py` (JSON in/out).
   Optional imports (numpy) degrade to a documented mode, never ImportError.
3. **HRR algebra.** Fact vectors are lossy *bundles* (content XOR entity
   parts). Unbinding a phase key from a bundle is algebraically meaningless.
   Composition (probe/related/reason) happens in the SQL entity graph; HRR
   only ranks within the composed set. Do not "fix" retrieval by unbinding.
4. **Tests.** `python -m pytest -q` runs anywhere: it collects the core suite
   in every environment; provider tests (which import Hermes-environment
   modules) are skipped outside one — see `tests/conftest.py`. Never add
   network calls to tests.
5. **No secrets, no network in the engine.** This is a local-memory project.
   The engine and the recall path make no network calls; do not add telemetry,
   update checks, or external endpoints. The two sanctioned exceptions are
   `distill` and `flywheel` — user-invoked capture tools that fetch only from
   caller-supplied URLs (docs/distill.md, docs/flywheel.md): do not extend
   them to new hosts, do not rip them out, and keep their tests stubbed (no
   real network in tests).
6. **Commits and PRs.** Normal commits, author is the actual human (or their
   GitHub noreply identity). No `Co-authored-by:` trailer convention in this
   repo — agent-assisted work is committed like anything else. Work lands via
   short-lived feature branches and pull requests (`gh pr create`); no direct
   pushes to `main` (the protect-main discipline in CONTRIBUTING.md binds
   agent work too).
7. **Scan before you push.** This is a *public* repo that stores patterns for
   *personal* memory. Never push a branch, tag, or commit without first
   scanning what you are about to publish for secrets (tokens, keys, `.env`,
   `.db`/`.sqlite` files), personal paths, identities, and live memory-store
   content. Scan the diff for small changes; scan the full history before any
   visibility change (e.g. private → public). When in doubt, do not push.
8. **Release-time docs refresh.** A release PR is not version-bump-only: in
   the same commit the feature design doc's `Status:` line flips to
   `shipped`, and the README / ARCHITECTURE / skill refreshes land (tool
   counts, runtime-verified lines, CLI example block, parity line, SKILL
   description and usage bullet) — the checklist is in CONTRIBUTING.md
   ("Branches and releases").

Run the core suite and the eval before declaring any retrieval-adjacent
change done.
