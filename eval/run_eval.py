#!/usr/bin/env python3
"""Golden eval: search recall + broad-extract harvest.

Usage:
  python eval/run_eval.py                            # committed fixture + committed golden set (CI-safe)
  python eval/run_eval.py [db_path]                  # any existing store, committed golden set
  python eval/run_eval.py [db_path] [golden_json]    # any store + your own golden set

For live-store quality measurement, bring your own golden file: the committed
golden set is tied to the fictional Acme fixture, so its expectations do not
apply to a real store (a live-store run against it is a pipeline smoke test,
not a quality score). Shape your file like eval/golden.json: a list of
{"q": ..., "via": "search"|"probe"|"related"|"reason", "entities": [...] (reason
only), "expect": [fact_id, ...]} — fact IDs from YOUR store.

Two sections:
  search  recall@1/@3 over golden.json. Three modes, each 27/27 on the
          committed fixture:
            full            numpy present, hrr_weight=0.3
            hrr-off         numpy present, hrr_weight=0.0
            FTS5 fallback   numpy absent — weights auto-redistribute to
                            0.6/0.4/0.0 (FTS + Jaccard), no HRR term
          (the 'alice' probe is a near-tie; SQLite 3.46 breaks it cleanly for
          the shorter fact 6. An earlier SQLite version broke it the other
          way — the source of the historical 18/19 warning in #66.) The
          script reports whichever modes are runnable on the current python.
          TIBERIUS_EVAL_FUSION=rrf reruns the same modes under reciprocal-rank
          fusion (LIA-1366 experiment; blend stays the default). Under rrf the
          hrr-off/degraded modes drop the HRR term from the fusion with no
          weight redistribution — that is the experiment's mode-agnostic
          property, not a config difference.
  broad   exact-harvest check over broad_golden.json: each message must yield
          exactly the listed [statement, category] pairs (empty for negatives).

Known gaps: eval/known_gaps.json holds non-gating cases for the documented
gap classes (paraphrase discovery, ranking imperfection) — run_eval.py prints
their measured behavior in every mode but never fails on them. The golden gate
is @1-strict (baseline_fail = f1 < n), so a case that passes @3 but not @1
cannot join golden.json; it lives in known_gaps.json as a measured baseline.
Retrieval experiments (adopted or rejected) are recorded in
eval/EXPERIMENTS.md — record every one, including the dead ends.

Add queries to golden.json as they come up in real use; keep expect[0] = the fact
you want #1, other acceptable IDs after it. A FAIL line is either a regression or
a bad expectation — check the printed top hit before changing the query set. Add
broad cases the same way: run them against the live extractor first and commit
only verified expectations.

The fixture is deliberately synthetic (fictional Acme stack): this repo is public
and must never contain a real user's memory content.
"""
import json, os, sqlite3, sys, tempfile, types

HERE = os.path.dirname(os.path.abspath(__file__))
TIBERIUS_DIR = os.path.dirname(HERE)

# Load the core as an aliased package (same trick as the tests) — bare
# "store"/"retrieval" names would collide with whatever else is on PYTHONPATH.
pkg = types.ModuleType("tiberius_eval"); pkg.__path__ = [TIBERIUS_DIR]; sys.modules["tiberius_eval"] = pkg
import importlib.util as iu
for name in ("holographic", "store", "retrieval"):
    spec = iu.spec_from_file_location(f"tiberius_eval.{name}", f"{TIBERIUS_DIR}/{name}.py")
    mod = iu.module_from_spec(spec); sys.modules[f"tiberius_eval.{name}"] = mod; spec.loader.exec_module(mod)
MemoryStore = sys.modules["tiberius_eval.store"].MemoryStore
FactRetriever = sys.modules["tiberius_eval.retrieval"].FactRetriever
# Score-fusion knob for experiments (LIA-1366): "blend" (default, the committed
# baseline) or "rrf". Record rrf runs in eval/EXPERIMENTS.md.
FUSION = os.environ.get("TIBERIUS_EVAL_FUSION", "blend")
extract_statements = sys.modules["tiberius_eval.store"].extract_statements

def run_case(r, case):
    via, q = case.get("via", "search"), case["q"]
    if via == "search":
        return r.search(q, limit=5)
    if via == "probe":
        return r.probe(q, limit=5)
    if via == "related":
        return r.related(q, limit=5)
    return r.reason(case["entities"], limit=5)  # via == "reason"

def run_search_cases(r, cases):
    """Run one retriever over the golden set; return (hits1, hits3, failures)."""
    hits1 = hits3 = 0
    failures = []
    for case in cases:
        via, expect = case.get("via", "search"), case["expect"]
        res = run_case(r, case)
        ids = [f["fact_id"] for f in res]
        top = ids[0] if ids else None
        h1, h3 = top == expect[0], any(e in ids[:3] for e in expect)
        hits1 += h1; hits3 += h3
        mark = "ok  " if h1 else ("~   " if h3 else "FAIL")
        line = f"{mark} [{via:<7}] {case['q'][:42]!r:45} -> {top} (want {expect[0]})"
        if not h3:
            line += f"  top3={ids[:3]}"
            line += f"\n       hits: {[(f['fact_id'], f['content'][:60]) for f in res[:3]]}"
        print(line)
        if not h3:
            failures.append(case)
    n = len(cases)
    print(f"recall@1 {hits1}/{n}   recall@3 {hits3}/{n}")
    return hits1, hits3, failures

def run_known_gap_cases(r, cases, label):
    """Non-gating report for the documented gap classes (eval/known_gaps.json):
    measured behavior of queries the golden gate deliberately does not hold
    retrieval to (paraphrase discovery, ranking imperfection). Prints per-case
    results and a summary; NEVER affects the exit code — this is a ruler for
    the gaps, not a gate. When a change moves one of these numbers, record it
    in eval/EXPERIMENTS.md."""
    if not cases:
        return
    print(f"\n== known gaps ({label}, non-gating) ==")
    hits1 = hits3 = 0
    for case in cases:
        via, q = case.get("via", "search"), case["q"]
        res = run_case(r, case)
        ids = [f["fact_id"] for f in res]
        top = ids[0] if ids else None
        h1, h3 = top == case["expect"][0], any(e in ids[:3] for e in case["expect"])
        hits1 += h1; hits3 += h3
        mark = "ok  " if h1 else ("~   " if h3 else "MISS")
        print(f"{mark} [{via:<7}] {q[:42]!r:45} -> {top} (want {case['expect'][0]})")
        if case.get("note"):
            print(f"       {case['note']}")
    n = len(cases)
    print(f"known gaps ({label}): @1 {hits1}/{n}  @3 {hits3}/{n}"
          "  (non-gating baseline — see eval/EXPERIMENTS.md)")

def run_broad_cases():
    cases = json.load(open(os.path.join(HERE, "broad_golden.json")))
    hits = 0
    for case in cases:
        got = extract_statements(case["msg"], broad=True)
        got_pairs = [list(p) for p in ((s, c) for s, c, _t in got)]
        ok = got_pairs == case["expect"]
        hits += ok
        mark = "ok  " if ok else "FAIL"
        print(f"{mark} [extract] {case['msg'][:42]!r:45} -> {len(got_pairs)} statement(s)")
        if not ok:
            print(f"       expected: {case['expect']}")
            print(f"       got     : {got_pairs}")
    print(f"broad harvest {hits}/{len(cases)}")
    return hits, len(cases)

def open_store(tmp):
    if len(sys.argv) > 1:  # existing DB (live store): back it up, never mutate the original
        # SQLite backup API, not a file copy: a plain copy of a live WAL-mode DB
        # can miss the last un-checkpointed transactions.
        src = sqlite3.connect(sys.argv[1])
        dst = sqlite3.connect(tmp)
        with dst:
            src.backup(dst)
        dst.close(); src.close()
        return MemoryStore(db_path=tmp, hrr_dim=1024)
    s = MemoryStore(db_path=tmp, hrr_dim=1024)  # fresh fixture DB
    for f in json.load(open(os.path.join(HERE, "fixture.json"))):
        s.add_fact(f["content"])
    return s

def golden_path():
    return sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "golden.json")

def main():
    has_numpy = sys.modules["tiberius_eval.holographic"]._HAS_NUMPY
    tmp = os.path.join(tempfile.gettempdir(), f"tiberius_eval_{os.getpid()}.db")
    s = open_store(tmp)
    cases = json.load(open(golden_path()))

    # Known-gaps report: committed-fixture runs only — the gap queries reference
    # fixture fact ids, so they do not apply to a live store or custom golden file.
    kg_cases = []
    if len(sys.argv) == 1:
        kg_path = os.path.join(HERE, "known_gaps.json")
        if os.path.exists(kg_path):
            kg_cases = json.load(open(kg_path))

    n = len(cases)  # committed fixture = 27 cases; a custom golden file sets its own bar
    if has_numpy:
        print(f"== search (full, hrr_weight=0.3, fusion={FUSION}) ==")
        r_full = FactRetriever(MemoryStore(db_path=tmp, hrr_dim=1024), hrr_weight=0.3, fusion=FUSION)
        f1, f3, ffail = run_search_cases(r_full, cases)
        run_known_gap_cases(r_full, kg_cases, "full")
        print(f"\n== search (hrr-off, hrr_weight=0.0, fusion={FUSION}) ==")
        r_off = FactRetriever(MemoryStore(db_path=tmp, hrr_dim=1024), hrr_weight=0.0, fusion=FUSION)
        o1, o3, offail = run_search_cases(r_off, cases)
        run_known_gap_cases(r_off, kg_cases, "hrr-off")
        baseline_fail = f1 < n or o1 < n  # committed fixture: 27/27 in both modes
    else:
        # Without numpy the HRR term is off and weights auto-redistribute to
        # 0.6/0.4/0.0 (FTS + Jaccard); probe/related/reason degrade to keyword
        # search. Baseline on the current fixture: 27/27 (the 'alice' probe
        # near-tie breaks cleanly under SQLite 3.46; an earlier SQLite broke it
        # the other way — the historical 18/19 warning from #66). Under
        # fusion=rrf there is no redistribution: the HRR term is simply absent
        # from the fusion (LIA-1366's mode-agnostic property).
        print("WARNING: numpy not importable — running search in degraded mode (FTS + Jaccard, no HRR).")
        print(f"== search (degraded, no numpy, fusion={FUSION}) ==")
        r_fb = FactRetriever(MemoryStore(db_path=tmp, hrr_dim=1024), fusion=FUSION)
        f1, f3, ffail = run_search_cases(r_fb, cases)
        run_known_gap_cases(r_fb, kg_cases, "degraded")
        baseline_fail = f1 < n

    print("\n== broad extract ==")
    broad_hits, broad_total = run_broad_cases()

    s.close()
    os.unlink(tmp)
    # Non-zero exit on any FAIL so the CI gate catches regressions.
    search_fail = bool(ffail) or baseline_fail
    sys.exit(1 if search_fail or broad_hits < broad_total else 0)

if __name__ == "__main__":
    main()
