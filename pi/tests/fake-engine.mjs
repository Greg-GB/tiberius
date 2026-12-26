#!/usr/bin/env node
/**
 * Fake tiberius CLI engine for unit tests. Mimics the `python3 -m tiberius.cli`
 * contract (JSON on stdout; exit 1 with a JSON error on the failure path)
 * using deterministic in-memory fixtures — no Python, no DB, no network.
 *
 * Every invocation is appended as one JSON line to $TIBERIUS_FAKE_LOG so tests
 * can assert the exact engine calls the plugin wiring makes.
 *
 *   TIBERIUS_FAKE_LOG         log file for invocations (JSON lines)
 *   TIBERIUS_FAKE_SKILLS_DIR  fixture dir placed in skill-dir tags
 *   TIBERIUS_FAKE_HANDOFF     fixture lines for `handoff show` (one per line;
 *                             unset = no active handoff)
 *   TIBERIUS_FAKE_FAIL        if set to a command name, that command fails with
 *                             {"error": ...} + exit 1 (failure-swallowing tests)
 *
 * Fixtures mirror the SKILL.md dirs the test writes under TIBERIUS_FAKE_SKILLS_DIR
 * (alpha/beta/gamma/delta), plus an "orphan" catalog row with no skill-dir tag
 * (exercises memory_skill_load's error path). list/search order by
 * (keyword-hit count, trust_score DESC); `list` by trust_score DESC — the CLI
 * contract the plugin relies on.
 */
import { appendFileSync } from "node:fs";

const argv = process.argv.slice(2);
if (process.env.TIBERIUS_FAKE_LOG) {
  appendFileSync(process.env.TIBERIUS_FAKE_LOG ?? "",
    JSON.stringify({ argv, dreamDbEnv: process.env.TIBERIUS_DREAM_DB ?? null }) + "\n");
}

const skillsDir = process.env.TIBERIUS_FAKE_SKILLS_DIR ?? "";
const SKILLS = [
  { fact_id: 1, content: "alpha: memory recall, probe and related lookups", trust_score: 0.95, tags: `skill-id:alpha, skill-dir:${skillsDir}/alpha` },
  { fact_id: 2, content: "beta: memory add, update and remove writes", trust_score: 0.85, tags: `skill-id:beta, skill-dir:${skillsDir}/beta` },
  { fact_id: 3, content: "gamma: formatting reports as markdown", trust_score: 0.6, tags: `skill-id:gamma, skill-dir:${skillsDir}/gamma` },
  { fact_id: 4, content: "delta: shell command execution", trust_score: 0.4, tags: `skill-id:delta, skill-dir:${skillsDir}/delta` },
  { fact_id: 6, content: "big: a very large skill body", trust_score: 0.3, tags: `skill-id:big, skill-dir:${skillsDir}/big` },
  { fact_id: 5, content: "orphan: catalog row lacking a dir tag", trust_score: 0.2, tags: "skill-id:orphan" },
];
const FACTS = [
  { fact_id: 1001, content: "user prefers concise answers about memory work", trust_score: 0.9, tags: "" },
  { fact_id: 1002, content: "project database is local SQLite", trust_score: 0.7, tags: "" },
];

function fail(cmd) {
  console.log(JSON.stringify({ error: `fake engine failure: ${cmd}` }));
  process.exit(1);
}

// Single-letter tokens would substring-match everything; the real FTS
// stopwording is irrelevant here — just keep the fixtures deterministic.
function tokens(q) {
  return q.toLowerCase().split(/\s+/).filter((t) => t.length >= 3);
}
function hitCount(row, toks) {
  const c = row.content.toLowerCase();
  return toks.reduce((n, t) => (c.includes(t) ? n + 1 : n), 0);
}
function ranked(rows, query, top) {
  return rows
    .map((r) => [r, hitCount(r, tokens(query))])
    .filter(([, n]) => n > 0)
    .sort((a, b) => b[1] - a[1] || b[0].trust_score - a[0].trust_score)
    .slice(0, top)
    .map(([r]) => r);
}
function row(r) {
  return { fact_id: r.fact_id, content: r.content, category: r.category, trust_score: r.trust_score, tags: r.tags };
}

// argv: [--db PATH] <cmd> <args...>
const dbIdx = argv.indexOf("--db");
if (dbIdx >= 0) argv.splice(dbIdx, 2);
const [cmd, ...rest] = argv;
const flag = (name) => {
  const j = rest.indexOf(name);
  return j >= 0 ? rest[j + 1] : undefined;
};
const takeTop = () => {
  const t = flag("--top");
  return t ? parseInt(t, 10) : 5;
};

switch (cmd) {
  case "skill-sync": {
    if (process.env.TIBERIUS_FAKE_FAIL === "skill-sync") fail("skill-sync");
    const dirs = [];
    for (let k = 0; k < rest.length; k++) if (rest[k] === "--dir") dirs.push(rest[k + 1]);
    // Same report shape as the real CLI (cli.py _skill_sync).
    console.log(JSON.stringify({ dirs, skills: SKILLS.length - 1, added: [], updated: [], unchanged: [], pruned: [], skipped: [] }));
    break;
  }
  case "list": {
    if (process.env.TIBERIUS_FAKE_FAIL === "list") fail("list");
    const isSkill = flag("--category") === "skill";
    const rows = (isSkill ? SKILLS : FACTS).slice(0, takeTop()); // fixtures are trust-sorted
    console.log(JSON.stringify({ results: rows.map(row), count: rows.length }));
    break;
  }
  case "search": {
    if (process.env.TIBERIUS_FAKE_FAIL === "search") fail("search");
    const isSkill = flag("--category") === "skill";
    const rows = ranked(isSkill ? SKILLS : FACTS, rest[0] ?? "", takeTop());
    console.log(JSON.stringify({ results: rows.map(row), count: rows.length, total: rows.length }));
    break;
  }
  case "brief": {
    // Emulates cli.py brief (docs/brief.md): pool of non-skill matches, skills
    // lane capped by --skills, char/4 whole-fact budget fill (facts lane first,
    // skills the remainder — the real CLI's tiered fill), window marker via
    // total (the full matching pool). No entity graph in the fixtures, so
    // entity_only is always 0 here.
    const query = rest[0] ?? "";
    const budget = flag("--budget") ? parseInt(flag("--budget"), 10) : 300;
    const skillsCap = flag("--skills") ? parseInt(flag("--skills"), 10) : 2;
    const pool = ranked(FACTS, query, 20);
    const skillMatches = ranked(SKILLS, query, 20).slice(0, skillsCap);
    const facts = [];
    const skills = [];
    let used = 0;
    for (const f of pool) {
      const t = Math.ceil(f.content.length / 4);
      if (used + t > budget) continue; // whole-fact drop
      facts.push(row(f));
      used += t;
    }
    for (const s of skillMatches) {
      const t = Math.ceil(s.content.length / 4);
      if (used + t > budget) continue;
      skills.push(row(s));
      used += t;
    }
    console.log(JSON.stringify({ query, total: pool.length, entity_only: 0, count: facts.length, tokens: used, budget, facts, skills }));
    break;
  }
  case "drift": {
    if (process.env.TIBERIUS_FAKE_FAIL === "drift") fail("drift");
    // Emulates cli.py drift (docs/drift.md): two-sided pack — plan facts with
    // echo markers (2001 backed, 2002 unbacked), state facts (the FACTS
    // fixtures + created_at), split budget fill (budget//2 per side), and the
    // unbacked supplemental (omitted when empty — the fixtures always have an
    // unbacked claim, so it is always present here).
    const project = rest[0] ?? "";
    const budget = flag("--budget") ? parseInt(flag("--budget"), 10) : 300;
    const anchor = flag("--since") ?? "2025-12-31 00:00:00";
    const planAll = [
      { fact_id: 2001, content: "AcmeWidget plan: crate loads happen at the dock before dawn", category: "project", trust_score: 0.9, support: { count: 1, best: 0.75, echoes: [1001] } },
      { fact_id: 2002, content: "AcmeWidget policy: the ledger keeps status codes", category: "project", trust_score: 0.8, support: null },
    ];
    const stateAll = FACTS.map((f) => ({ ...f, created_at: "2026-01-01 00:00:00" }));
    const fill = (facts, b) => {
      const out = [];
      let used = 0;
      for (const f of facts) {
        const t = Math.ceil(f.content.length / 4);
        if (used + t > b) continue; // whole-fact drop
        out.push(f);
        used += t;
      }
      return { out, used };
    };
    const half = Math.floor(budget / 2);
    const p = fill(planAll, half);
    const s = fill(stateAll, budget - half);
    const out = {
      project,
      anchor,
      budget,
      tokens: p.used + s.used,
      plan: { total: planAll.length, count: p.out.length, facts: p.out },
      state: { total: stateAll.length, count: s.out.length, facts: s.out },
    };
    const unbacked = planAll.filter((f) => f.support === null);
    if (unbacked.length) {
      out.unbacked = unbacked;
      out.note = `${unbacked.length} of ${planAll.length} plan facts have no state echo >= 0.15 since ${anchor} — verify before treating it as drift`;
    }
    console.log(JSON.stringify(out));
    break;
  }
  case "feedback": {
    if (process.env.TIBERIUS_FAKE_FAIL === "feedback") fail("feedback");
    const [fid, rating] = rest;
    const ids = String(fid).split(",").filter(Boolean);
    if (ids.length === 1) {
      console.log(JSON.stringify({ fact_id: Number(ids[0]), rating, trust_delta: rating === "helpful" ? 0.1 : -0.1 }));
    } else {
      // Emulates cli.py feedback batch (docs/batch.md): same rating per id, per-item results.
      console.log(JSON.stringify({ applied: ids.length, results: ids.map((id) => ({ fact_id: Number(id), rating, old_trust: 0.5, new_trust: rating === "helpful" ? 0.6 : 0.4, ok: true })) }));
    }
    break;
  }
  case "add-batch": {
    if (process.env.TIBERIUS_FAKE_FAIL === "add-batch") fail("add-batch");
    // Emulates cli.py add-batch (docs/batch.md): a JSON array on stdin →
    // {"added", "duplicates", "fact_ids"}; fake fact ids are deterministic.
    let input = "";
    process.stdin.setEncoding("utf8");
    for await (const chunk of process.stdin) input += chunk;
    const items = input.trim() ? JSON.parse(input) : [];
    console.log(JSON.stringify({ added: items.length, duplicates: 0, fact_ids: items.map((_, i) => 9000 + i) }));
    break;
  }
  case "show": {
    if (process.env.TIBERIUS_FAKE_FAIL === "show") fail("show");
    // Emulates cli.py show (docs/show.md): one fact by id — the full row plus
    // entities; unknown id is the CLI's JSON error + exit 1.
    const arg = rest[0] ?? "";
    const hit = FACTS.find((f) => f.fact_id === Number(arg));
    if (!hit) {
      console.log(JSON.stringify({ error: `fact_id ${arg} not found` }));
      process.exit(1);
    }
    console.log(JSON.stringify({ fact: { fact_id: hit.fact_id, content: hit.content, category: "general", tags: hit.tags, trust_score: hit.trust_score, retrieval_count: 0, helpful_count: 0, created_at: "2026-01-01 00:00:00", updated_at: "2026-01-01 00:00:00", entities: [{ name: "User", aliases: [] }] } }));
    break;
  }
  case "entities": {
    if (process.env.TIBERIUS_FAKE_FAIL === "entities") fail("entities");
    // Emulates cli.py entities (docs/entities.md): a bare JSON array — one object per
    // entity (name, aliases, fact_count), sorted by fact_count desc then name asc;
    // --top caps the list (default 20).
    const all = [
      { name: "AcmeWidget", aliases: ["AW"], fact_count: 2 },
      { name: "User", aliases: [], fact_count: 1 },
    ];
    const top = flag("--top") ? parseInt(flag("--top"), 10) : 20;
    console.log(JSON.stringify(all.slice(0, top)));
    break;
  }
  case "stats": {
    if (process.env.TIBERIUS_FAKE_FAIL === "stats") fail("stats");
    // Emulates cli.py stats (docs/stats.md): the aggregate orientation object.
    // TIBERIUS_FAKE_TOTAL overrides the fact total (cold-store tests).
    console.log(JSON.stringify({
      total: Number(process.env.TIBERIUS_FAKE_TOTAL ?? 42),
      entities: 2,
      by_category: { general: 2, skill: 40 },
      trust_buckets: { "0.5-0.7": 40, "0.7+": 2 },
      stale_count: 0,
    }));
    break;
  }
  case "probe": {
    if (process.env.TIBERIUS_FAKE_FAIL === "probe") fail("probe");
    // Emulates cli.py probe (docs/probe-union.md): trailing names are the entity set
    // (one name: that entity; several: union, any of them).
    const names = rest;
    console.log(JSON.stringify({
      results: names.map((n, i) => ({ fact_id: i + 1, content: `linked to ${n}`, category: "general" })),
      count: names.length,
    }));
    break;
  }
  case "extract": {
    let input = "";
    process.stdin.setEncoding("utf8");
    for await (const chunk of process.stdin) input += chunk;
    const msgs = input.trim() ? JSON.parse(input) : [];
    // Mirrors the real CLI contract: {"added": N} (cli.py extract). The fake
    // approximates N as one extracted statement per message.
    console.log(JSON.stringify({ added: msgs.length }));
    break;
  }
  case "dream": {
    // Emulates cli.py dream mark (docs/dreaming.md): record one mark; the
    // queue's idempotency key is (source, session, event, turn) — the fake
    // just acks.
    if (process.env.TIBERIUS_FAKE_FAIL === "dream") fail("dream");
    console.log(JSON.stringify({ marked: { event: flag("--event"), source: flag("--source") } }));
    break;
  }
  case "handoff": {
    if (process.env.TIBERIUS_FAKE_FAIL === "handoff") fail("handoff");
    const [op, ...hoRest] = rest;
    if (op === "show") {
      // Emulates cli.py handoff show (docs/handoff.md): the scope's active
      // handoff rows. TIBERIUS_FAKE_HANDOFF carries one line per row (the
      // fixture); unset = no active handoff. Rows carry age_days so the
      // section's age marker is exercised.
      const lines = (process.env.TIBERIUS_FAKE_HANDOFF ?? "").split("\n").filter(Boolean);
      const rows = lines.map((content, i) => ({
        fact_id: 3001 + i, content, category: "handoff",
        tags: `handoff:${flag("--scope") ?? ""}`, trust_score: 0.5,
        created_at: "2026-12-15 00:00:00", updated_at: "2026-12-15 00:00:00", age_days: 2,
      }));
      console.log(JSON.stringify({ scope: flag("--scope") ?? "", results: rows, count: rows.length }));
      break;
    }
    // set/clear/promote: ack with the echoed args (tests assert the argv,
    // including --scope, not the effects).
    console.log(JSON.stringify({ ok: true, cmd, args: rest }));
    break;
  }
  case "add":
  case "update":
  case "remove":
  case "supersede":
  case "merge":
  case "related":
  case "reason":
  case "checkpoint":
  case "hygiene":
  case "contradict": {
    // Write/maintenance surface: ack with the echoed args (tests assert the
    // argv, including --origin, not the effects).
    console.log(JSON.stringify({ ok: true, cmd, args: rest }));
    break;
  }
  case "backup-sweep": {
    if (process.env.TIBERIUS_FAKE_FAIL === "backup-sweep") fail("backup-sweep");
    // Emulates cli.py backup-sweep (docs/backup.md §Scheduled regime). The
    // regime itself (dest/interval/keep, age gate, rotation, lock) is the
    // Python suite's job — the hook only triggers, so the fake reports the
    // swept flag the hook's telemetry reads. TIBERIUS_FAKE_SWEEP=fresh flips
    // it to the skip path.
    const swept = process.env.TIBERIUS_FAKE_SWEEP !== "fresh";
    console.log(JSON.stringify({
      swept,
      dest: "<fake>",
      interval_hours: 24,
      keep: 14,
      reason: swept ? "stale: newest snapshot was 30.0 h old" : "fresh: newest snapshot is 0.1 h old (interval 24 h)",
    }));
    break;
  }
  default:
    fail(cmd ?? "(no command)");
}
