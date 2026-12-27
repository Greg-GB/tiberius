## What changed

<!-- one or two sentences -->

## Tests

<!-- `python -m pytest -q` output (core suite at minimum) -->

## Golden eval (required if store.py / retrieval.py / holographic.py changed)

| | recall@1 | recall@3 |
|---|---|---|
| before | | |
| after | | |

<!-- baseline: 27/27 @1, 27/27 @3 (27 golden queries; the non-gating known_gaps.json baselines are @1 0/4, @3 1/4). If a change is meant to move these, say which direction and why, update eval/golden.json in this PR, and record the experiment in eval/EXPERIMENTS.md. -->

## Harness impact

<!-- which adapter(s) does this touch: Hermes provider / CLI / OpenCode plugin / core only -->

## Behavior changes

<!-- anything that changes what an existing install does (defaults, output shape, new tools); release notes are built from this line — "none" is a valid answer -->
