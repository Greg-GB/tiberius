# Tiberius Memory

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](pyproject.toml)
[![Tests](https://github.com/Greg-GB/tiberius/actions/workflows/tests.yml/badge.svg)](https://github.com/Greg-GB/tiberius/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/tag/Greg-GB/tiberius?label=release)](https://github.com/Greg-GB/tiberius/tags)

Local SQLite memory engine: structured facts with trust scoring and
feedback training, FTS5 search, entity-graph compositional retrieval with
HRR vector reranking, and a skill catalog. Harness-agnostic core with one
adapter per harness — **no server, no service**: every harness runs the
engine locally against its own DB file.

Tiberius is a fork of [hermes-plugin-holographic](https://github.com/NousResearch/hermes-plugin-holographic)
(Nous Research, MIT). The original repo is archived; the upstream project
continues at [itpartypattaya/hermes-plugin-holographic](https://github.com/itpartypattaya/hermes-plugin-holographic).
What's different: [docs/upstream-changes.md](docs/upstream-changes.md).

## A note on provenance

Tiberius was developed with local AI on local hardware: an AI coding
agent running a local model on the owner's own GPU box wrote the code,
and a human reviewed it. No AI subscriptions, no cloud coding
assistants. It is used the same way every day — Tiberius is the memory
layer for local-model agents in exactly that workflow, so the project
is its own testbed: the local models that build it are the ones that
run on it. The whole codebase is small enough to read in one sitting,
and every push is gated in CI by the core test suite, the plugin unit
tests, and a 27-query golden recall eval. But it will store **your
personal memory**: read the code and verify the parts you rely on
before you trust it with your data.

## Why this exists

- **Completely local.** Everything lives in one SQLite file on your machine — no cloud, no
  API keys, no telemetry. The engine makes no network calls; the only network surfaces
  tiberius ships are the two user-invoked capture commands (`distill`, `flywheel`), which
  fetch only from URLs you supply — see "Where 'local' ends" below.
- **Free.** MIT-licensed, stdlib-only core (NumPy optional), nothing to bill per token or
  per seat.
- **Multiple harnesses, one memory model.** A single harness-agnostic core with one thin
  adapter per harness (Hermes in-process, OpenCode native plugin, Pi native extension,
  anything else over a local CLI). Each harness keeps its own DB file — there is no central
  memory server to point containers at.
- **A real retrieval bug fixed.** The upstream HRR algebra could not compose queries across
  entities; that fix plus a golden-query eval gate is the reason the fork exists
  ([details](docs/upstream-changes.md)).

**Where "local" ends.** The engine itself makes no network calls — but recall
is *for* a model, and every adapter hands recalled facts to the calling
harness's model context (Hermes `prefetch`, the OpenCode `context` hook, Pi's
section injection, any CLI caller). When that model is hosted, the recalled
content crosses to its provider: "your memory never leaves the box" is true
of the store, not of the conversation. The egress boundary belongs to the
harness — the same one any context-injecting memory tool has — stated here so
no caller over-trusts the "local" label (the full statement:
[ARCHITECTURE.md](ARCHITECTURE.md), Adapters section).

The ingest side has its own boundary: the only network surfaces tiberius
ships are the two user-invoked capture commands — `distill` (a read-only GET
of a board's notes at a URL you pass) and `flywheel` (a read-only GET of the
Cursus journal at `$CURSUS_BASE_URL` you configure; the `--journal-db` local
path uses no network). Both are caller-directed, neither has a hardcoded
host, neither runs unattended — [SECURITY.md](SECURITY.md) carries the same
inventory.

## How it works

Two paths over one local SQLite file: the **write path** extracts statements
and named entities from session content into the store; the **read path**
composes results in the SQL entity graph (which facts connect which
entities) and ranks within that set with HRR phase-vector similarity when
NumPy is available — without it, FTS5 + keyword scoring only.

```mermaid
flowchart LR
    subgraph H["Harnesses — each machine/container runs its own local copy"]
        HM["Hermes"]
        OC["OpenCode"]
        PI["Pi"]
        OT["anything else"]
    end
    A["adapter — in-process plugin (Hermes) or local JSON CLI (all others)"]
    subgraph T["tiberius core — Python, no network"]
        E["extract: regex statements + named entities"]
        R["retrieval: search · probe · related · reason"]
        S[("one SQLite file<br/>facts · FTS5 · entity graph · trust")]
    end
    HM --> A
    OC --> A
    OT --> A
    A -- "write" --> E
    A -- "read" --> R
    A -. "feedback: helpful / unhelpful" .-> S
    E --> S
    R -- "compose in entity graph, rank within set with HRR" --> S
    S --> R
```

The code map (deep dive: [ARCHITECTURE.md](ARCHITECTURE.md)):

| File | Role |
|------|------|
| `store.py` | fact store (SQLite + FTS5), entity + regex statement extraction |
| `retrieval.py` | search / probe / related / reason — SQL entity graph composes, HRR ranks within the set |
| `brief.py` | `brief`: the token-budgeted context pack ([design](docs/brief.md)) |
| `drift.py` | `drift`: the two-sided plan/state comparison ([design](docs/drift.md)) |
| `distill.py` | `distill`: the board done-note capture pipeline ([design](docs/distill.md)) |
| `holographic.py` | HRR phase-vector algebra (numpy optional; keyword mode without it) |
| `provider.py` | Hermes `MemoryProvider` adapter (in-process) → [docs/hermes.md](docs/hermes.md) |
| `cli.py` | generic JSON entrypoint for every other harness → [docs/cli.md](docs/cli.md) |
| `opencode/` | native OpenCode V2 plugin → [docs/opencode.md](docs/opencode.md) |
| `pi/` | native Pi extension → [docs/pi.md](docs/pi.md) |
| `eval/` | golden-query recall harness (27 queries, CI-gated) |

## What's changed vs upstream (highlights)

- **HRR algebra fix + compositional `reason()`**: composition happens in the SQL entity graph, HRR only ranks within the composed set — including facts linking *multiple* entities, the query class upstream could not answer at all.
- **Standalone core**: no harness dependencies; stdlib-only fallbacks, numpy optional.
- **Harness adapters with operation parity**: the same recall, write, feedback, and handoff surface on Hermes, OpenCode, Pi, and the CLI ([full tool reference](docs/tools.md)).
- **A memory engine with a feedback loop**: trust scores trained by helpful/unhelpful ratings, provenance on every write, staleness annotation, hygiene and contradiction scans, opt-in offline [dreaming](docs/dreaming.md) consolidation.
- **Quality gates**: core test suite + a 27-query golden recall eval that any retrieval change must not regress (baseline recall@1 27/27, recall@3 27/27).

Full list, feature by feature: [docs/upstream-changes.md](docs/upstream-changes.md).

## Feature matrix

| Surface | Hermes | OpenCode | Pi | CLI |
|---------|:------:|:--------:|:--:|:---:|
| Recall (search / probe / show / entities / related / reason / brief / drift) | ✓ | ✓ | ✓ | ✓ |
| Write (add / batch / update / remove / supersede / merge) | ✓ | ✓ | ✓ | ✓ |
| Browse + train (list / stats / feedback) | ✓ | ✓ | ✓ | ✓ |
| Session handoff (checkpoint) | ✓ | ✓ | ✓ | ✓ |
| Directory handoff (cross-session, auto-surfaced) | ✓ | ✓ auto | ✓ auto | ✓ |
| Context injection + session-end extraction | ✓ | ✓ | ✓ | via `extract` |
| Skill catalog (opt-in) | ✓ | ✓ | ✓ + native discovery | via `skill-sync` |
| Dream marks (opt-in) | via CLI | ✓ auto | ✓ auto | ✓ |
| Store maintenance (hygiene / contradict) | ✓ | — | — | ✓ |
| Store backup (`backup` / `backup-sweep`) | — | — | ✓ auto | ✓ |
| Board distill (`distill`, user-invoked) | — | — | — | ✓ |
| Dream share export/import | — | — | — | ✓ |
| Cross-store recall (`read_stores`, opt-in) | ✓ | — | — | — |

Per-tool detail and harness deltas: [docs/tools.md](docs/tools.md).

## Install

**Prerequisites for all paths: Python 3.11+.** CPython ships the `sqlite3`
module, which is the engine Tiberius reads and writes with — **there is no
separate SQLite to install**: the store is a file, not a service. Optional:
NumPy (`pip install numpy`) for HRR reranking; without it the engine degrades
to keyword mode (FTS5 + Jaccard; entity composition still works via SQL).
Details: [Prerequisites](#prerequisites).

### CLI (one-liner or pipx)

```sh
curl -fsSL https://raw.githubusercontent.com/Greg-GB/tiberius/main/install.sh | sh
```

Installs the `tiberius` CLI with pipx (a private venv under `~/.local`
as fallback); no compiler, Python 3.11+. This is the script committed at
[`install.sh`](install.sh) in this repo — review it first, or run it
locally with `sh install.sh`. The `byram.ai/install/tiberius` mirror
serves the same script. Pin a version with `TIBERIUS_VERSION=vX.Y.Z`;
choose the install root with `PREFIX=...`.

### Hermes

```bash
git clone https://github.com/Greg-GB/tiberius ~/.hermes/plugins/tiberius
# then enable in config.yaml: plugins.enabled: [tiberius], and `hermes memory setup`
```

Full setup, config keys, uninstall: [docs/hermes.md](docs/hermes.md).

### OpenCode (native V2 plugin)

```bash
git clone https://github.com/Greg-GB/tiberius /opt/tiberius
# then add a plugins entry to opencode.json pointing at file:///opt/tiberius/opencode
```

Full setup, options, uninstall: [docs/opencode.md](docs/opencode.md).

### Pi (native extension)

```bash
pi install git:github.com/Greg-GB/tiberius@v0.14.0   # pi ≥ 1.7, one command
```

Full setup (incl. the manual clone path), options, uninstall:
[docs/pi.md](docs/pi.md).

### Any other harness

Every adapter is a thin wrapper over one JSON CLI — point anything at it:

```bash
PYTHONPATH=/opt python3 -m tiberius.cli --db ~/.tiberius/memory.db add "the deploy key is in vault"
PYTHONPATH=/opt python3 -m tiberius.cli --db ~/.tiberius/memory.db search "deploy"
```

All output is JSON — a `search` looks like:

```json
{"results": [{"fact_id": 1, "content": "the deploy key is in vault",
  "category": "general", "trust_score": 0.5, "origin": "cli",
  "score": 0.33, "age_days": 0, "...": "remaining fields omitted"}],
 "count": 1, "total": 1}
```

Full command reference: [docs/cli.md](docs/cli.md). With `pip install` instead of a clone,
the same CLI is also on PATH as the `tiberius` command (no PYTHONPATH juggling).

## Your data

The store is a single SQLite file, created automatically on first use —
nothing to install or provision. Where it lives:

| Harness | Default location | Override |
|---------|------------------|----------|
| Hermes | `$HERMES_HOME/tiberius_store.db` | `plugins.tiberius.db_path` in `config.yaml` |
| OpenCode | `~/.tiberius/memory.db` | `options.db` in `opencode.json` |
| Pi | `~/.tiberius/memory.db` | `db` in `~/.tiberius/pi.json` (or `TIBERIUS_DB`) |

When skill sync is enabled (either harness's skill option), the same file also
holds one `skill`-category fact per `SKILL.md` — it moves, backs up, and
deletes with the file like everything else.

To move your memory, move the file. To back it up, use `tiberius backup` — it
copies the store (and dream queue) with SQLite's online backup API, safe while
the agent runs, finalized to a single self-contained file, and verified with an
integrity check (docs/backup.md). A plain file copy of a live WAL-mode DB can
miss the most recent writes. To inspect it, use any SQL
tool — no `sqlite3` CLI needed; Python's stdlib (a requirement anyway) does
it. Node.js users: the file is plain SQLite in WAL mode — open it directly
(e.g. with `better-sqlite3`, read-only) for standard SQL and FTS5 queries;
full retrieval quality (HRR reranking) lives in the Python engine.

```bash
python3 -c "
import sqlite3
for r in sqlite3.connect('tiberius_store.db').execute(
        'SELECT fact_id, content, trust_score FROM facts ORDER BY fact_id DESC LIMIT 10'):
    print(r)
"
```

## Documentation

Every feature has a design doc in [`docs/`](docs/) — the behavior, the
rationale, and the gates.

**Start here**

| Doc | What it covers |
|-----|----------------|
| [ARCHITECTURE.md](ARCHITECTURE.md) | data model, HRR algebra, retrieval flows, concurrency rules, pitfall list |
| [docs/upstream-changes.md](docs/upstream-changes.md) | the full fork changelog, feature by feature |
| [docs/tools.md](docs/tools.md) | canonical tool reference + per-harness surface matrix |

**Harness setup**

| Doc | Harness |
|-----|---------|
| [docs/hermes.md](docs/hermes.md) | Hermes: install, config keys, uninstall |
| [docs/opencode.md](docs/opencode.md) | OpenCode: install, options, tools, failure modes, uninstall |
| [docs/pi.md](docs/pi.md) | Pi: install, options, tools, failure modes, uninstall |
| [docs/cli.md](docs/cli.md) | the JSON CLI — every verb, for any other harness |

**Concepts and features**

| Doc | Topic |
|-----|-------|
| [brief](docs/brief.md) | the token-budgeted context pack |
| [drift](docs/drift.md) | the two-sided plan/state comparison |
| [skill-retrieval](docs/skill-retrieval.md) | the skill catalog: sync, ranked blocks, usage feedback |
| [dreaming](docs/dreaming.md) | opt-in offline memory consolidation |
| [dream-share](docs/dream-share.md) | agent-to-agent bundle exchange |
| [cross-store](docs/cross-store.md) | read-only shared stores (cross-profile recall) |
| [provenance](docs/provenance.md) | origin stamps and filters |
| [staleness](docs/staleness.md) | age annotation on recall rows |
| [episodic-convention](docs/episodic-convention.md) | storing dated decisions and events |
| [auto-extract](docs/auto-extract.md) | broad declarative harvesting (opt-in) |
| [distill](docs/distill.md) | board done-note capture; a board integration is available with [Liaisely](https://github.com/Greg-GB/liaisely) |
| [flywheel](docs/flywheel.md) | the Cursus journal learning loop: recurring failures -> rules + evals |

**Store operations**

| Doc | Topic |
|-----|-------|
| [checkpoint](docs/checkpoint.md) | session handoff lines |
| [handoff](docs/handoff.md) | directory handoff (cross-session, auto-surfaced) |
| [merge](docs/merge.md) · [supersede](docs/supersede.md) · [batch](docs/batch.md) | atomic fold, replacement, bulk write |
| [hygiene](docs/hygiene.md) | the store health report |
| [reextract](docs/reextract.md) | entity-link repair |
| [show](docs/show.md) · [entities](docs/entities.md) · [stats](docs/stats.md) | read-side helpers |
| [since](docs/since.md) · [search-categories](docs/search-categories.md) | time and pool filters |
| [filler-gate](docs/filler-gate.md) | zero-signal query short-circuit |
| [pool-counters](docs/pool-counters.md) · [fallback-counter](docs/fallback-counter.md) · [query-misses](docs/query-misses.md) | retrieval telemetry |
| [probe-union](docs/probe-union.md) | multi-entity probe semantics |
| [eval](docs/eval.md) | the golden-query recall harness |

## Prerequisites

**Python 3.11+** — required for both harness paths (Hermes runs on it; the
OpenCode and Pi adapters shell out to `python3`). CPython ships the `sqlite3`
module, which is the engine Tiberius reads and writes with — **there is no
separate SQLite to install**: the store is a file, not a service.

CI exercises Python 3.11–3.14 on Ubuntu 24.04; Windows is not exercised in CI.

Getting Python, if you don't have it:

- macOS: `brew install python`
- Debian/Ubuntu: `sudo apt install python3`
- Containers: make sure `python3` is in the image (e.g. `apt-get install -y python3`)

Verify: `python3 -c "import sqlite3; print(sqlite3.sqlite_version)"`

Optional:

- **NumPy** — `pip install numpy`. Without it the engine degrades to keyword
  mode (FTS5 + Jaccard; entity composition still works via SQL, HRR reranking
  off).
- **`sqlite3` CLI** — only if you want to inspect the DB without Python
  (the [Your data](#your-data) snippet works with stdlib alone):
  macOS ships it; Debian/Ubuntu `sudo apt install sqlite3`; Alpine `apk add sqlite`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) — the one rule that matters: retrieval
changes must not regress the golden eval (fixture baseline recall@1 27/27,
recall@3 27/27). Usage questions and troubleshooting: the **Question /
support** issue template. AI coding agents: [AGENTS.md](AGENTS.md). Security
policy: [SECURITY.md](SECURITY.md).

## Development

```bash
python -m pytest -q            # core suite — Python 3.11+ and pytest, nothing else
python eval/run_eval.py        # golden recall eval — must stay at 27/27 @1 and @3
```

Run the eval with a Python that has numpy for the full and hrr-off modes;
without numpy the script runs the degraded mode (FTS + Jaccard, no HRR) —
the committed baseline is 27/27 in every mode. Pass a
DB path to eval against your own live store. Provider tests need a Hermes
environment — with one import-level smoke test that runs everywhere
([CONTRIBUTING.md](CONTRIBUTING.md) explains the CI gap). The
fixture is synthetic data owned by this repo — never edited to chase a
ranking. Deep dive for anyone changing the code:
[ARCHITECTURE.md](ARCHITECTURE.md).