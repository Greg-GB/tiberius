/**
 * Unit tests for the tiberius pi extension (pi/index.ts). The "engine" is the
 * fake Node engine (tests/fake-engine.mjs) standing in for
 * `python3 -m tiberius.cli` with the same output contract (JSON on stdout,
 * exit 1 with a JSON error on the failure path), so the interesting
 * behaviors — stdin flow, arg order, structured-error surfacing, timeout,
 * section injection, the skill flow (sync → floor → per-run search → usage
 * feedback), extraction deltas, and dream marks — are exercised without
 * Python and without network. No test may call out (repo rule: local-memory,
 * nothing phones home).
 *
 * Run: npm test  (node --test with type stripping; Node >= 22.6)
 */
import { execFileSync } from "node:child_process";
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

import tiberiusPi, {
  SKILL_BODY_MAX,
  activeChildren,
  applyFactChange,
  callEngine,
  correctionCue,
  createTiberiusPi,
  factIdOfLine,
  failedToolEntries,
  freshInjectionFacts,
  freshUserEntries,
  loadPiOptions,
  messageText,
  renderBrief,
  renderDrift,
  renderHandoffLines,
  renderMemorySection,
  ageMarker,
  renderSkillBlock,
  runEngine,
  skillDescription,
  skillDirOf,
  skillIdOf,
  skillLoadNames,
  skillSyncArgs,
  truncateText,
} from "../index.ts";

const tmp = mkdtempSync(join(tmpdir(), "tiberius-pi-test-"));
const LOG = join(tmp, "engine.log");
const DB = join(tmp, "memory.db");
const DREAM_DB = join(tmp, "dream.db");
const SKILLS_DIR = join(tmp, "skills");
const FAKE = join(fileURLToPath(new URL("./fake-engine.mjs", import.meta.url)));

// Skill fixture dirs (the fake engine puts these in skill-dir tags; the
// bodies are what memory_skill_load reads back).
for (const [name, body] of [
  ["alpha", "ALPHA SKILL BODY\nrecall guidance"],
  ["beta", "BETA SKILL BODY\nwrite guidance"],
  ["gamma", "GAMMA SKILL BODY\nformatting guidance"],
  ["delta", "DELTA SKILL BODY\nshell guidance"],
] as const) {
  mkdirSync(join(SKILLS_DIR, name), { recursive: true });
  writeFileSync(join(SKILLS_DIR, name, "SKILL.md"), `---\nname: ${name}\ndescription: ${name} fixture skill\n---\n\n${body}`);
}
// The "big" skill: a body deliberately over the 32 KiB load cap.
mkdirSync(join(SKILLS_DIR, "big"), { recursive: true });
writeFileSync(
  join(SKILLS_DIR, "big", "SKILL.md"),
  `---\nname: big\ndescription: a very large skill body\n---\n\nBIG SKILL BODY\n${"x".repeat(33000)}`,
);

process.env.TIBERIUS_FAKE_LOG = LOG;
process.env.TIBERIUS_FAKE_SKILLS_DIR = SKILLS_DIR;

// --- mock pi / ctx ---------------------------------------------------------

function makePi() {
  const handlers = new Map<string, any[]>();
  const tools: any[] = [];
  return {
    handlers,
    tools,
    on(event: string, h: any) {
      const arr = handlers.get(event) ?? [];
      arr.push(h);
      handlers.set(event, arr);
      return () => {
        const a = handlers.get(event);
        const i = a ? a.indexOf(h) : -1;
        if (i >= 0) a.splice(i, 1);
      };
    },
    registerTool(def: any) {
      tools.push(def);
      return def;
    },
  };
}

function makeCtx(sessionId = "sess-1") {
  return {
    sessionManager: {
      getSessionId: () => sessionId,
      getSessionFile: () => join(tmp, `${sessionId}.jsonl`),
      getEntries: () => (makeCtx as any)._entries ?? [],
    },
    ui: { notify: () => {} },
    cwd: tmp,
    isIdle: () => true,
  };
}
function ctxWithEntries(entries: any[], sessionId = "sess-1") {
  const ctx = makeCtx(sessionId);
  ctx.sessionManager.getEntries = () => entries;
  return ctx;
}

async function fire(pi: any, event: string, payload: any, ctx: any): Promise<any> {
  const arr = pi.handlers.get(event) ?? [];
  assert.ok(arr.length > 0, `no ${event} handler registered`);
  return arr[0](payload, ctx);
}

function userRunEvent(prompt: string) {
  return {
    type: "before_agent_start",
    messageType: "user",
    prompt,
    systemPrompt: "base system prompt",
    systemPromptOptions: { sections: {} },
  };
}

function entry(id: string, message: any) {
  return { type: "message", id, parentId: null, timestamp: "2026-01-01T00:00:00Z", message };
}
const userEntry = (id: string, text: string) => entry(id, { role: "user", content: text, timestamp: 1 });
const toolResultEntry = (id: string, toolCallId: string, toolName: string, text: string, isError: boolean) =>
  entry(id, { role: "toolResult", toolCallId, toolName, content: [{ type: "text", text }], isError, timestamp: 3 });
const assistantReadEntry = (id: string, toolCallId: string, path: string) =>
  entry(id, {
    role: "assistant",
    content: [{ type: "toolCall", id: toolCallId, name: "read", arguments: { path } }],
    timestamp: 2,
  });

// Engine-call log helpers (the fake appends one JSON line per invocation,
// raw argv including --db; these strip the --db pair).
function calls(cmd?: string): string[][] {
  if (!existsSync(LOG)) return [];
  return readFileSync(LOG, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((l) => JSON.parse(l).argv as string[])
    .map((a) => {
      const i = a.indexOf("--db");
      return i >= 0 ? [...a.slice(0, i), ...a.slice(i + 2)] : a;
    })
    .filter((a) => (cmd ? a[0] === cmd : true));
}
function resetLog() {
  writeFileSync(LOG, "");
}

// Same log, unfiltered: the raw argv plus the dream path the child resolved
// from env (TIBERIUS_DREAM_DB rides the child env — see index.ts: the dream
// path is never a subcommand-level flag, argparse refuses it after the verb).
function rawCalls(cmd?: string): { argv: string[]; dreamDbEnv: string | null }[] {
  if (!existsSync(LOG)) return [];
  return readFileSync(LOG, "utf8")
    .trim()
    .split("\n")
    .filter(Boolean)
    .map((l) => JSON.parse(l) as { argv: string[]; dreamDbEnv: string | null })
    .filter((e) => {
      if (!cmd) return true;
      const i = e.argv.indexOf("--db"); // strip the --db pair like calls() does
      const stripped = i >= 0 ? [...e.argv.slice(0, i), ...e.argv.slice(i + 2)] : e.argv;
      return stripped[0] === cmd;
    });
}

// The backup sweep (docs/backup.md §Scheduled regime) is fire-and-forget on
// session start and every settle — tests asserting on call totals either wait
// for it (until) or exclude it (nonSweep); they never race it.
function nonSweep(): string[][] {
  return calls().filter((a) => a[0] !== "backup-sweep");
}

// Fire-and-forget engine calls (the backup sweep) land in the log a tick
// after the handler returns — poll for them instead of racing the child.
async function until(pred: () => boolean, ms = 3000): Promise<void> {
  const t0 = Date.now();
  while (!pred()) {
    if (Date.now() - t0 > ms) throw new Error("timed out waiting for the engine call");
    await new Promise((r) => setTimeout(r, 20));
  }
}

// The standard wiring: fake engine + temp db.
function wire(opts: Record<string, unknown> = {}) {
  resetLog();
  const pi = makePi();
  const cleanup = createTiberiusPi(pi as any, {
    db: DB,
    engine: ["node", FAKE],
    ...opts,
  });
  return { pi, cleanup };
}

// --- engine subprocess layer -----------------------------------------------

test("runEngine feeds input to the engine's stdin (extract regression)", async () => {
  const r = await runEngine(["cat"], [], [], JSON.stringify({ hello: "world" }), undefined, 5000);
  assert.deepEqual(r, { hello: "world" });
});

test("runEngine forwards baseArgs before command args", async () => {
  const script = join(tmp, "echo-args.sh");
  writeFileSync(
    script,
    "#!/bin/sh\nprintf '['\nsep=''\nfor a in \"$@\"; do printf '%s\"%s\"' \"$sep\" \"$a\"; sep=','; done\nprintf ']'\n",
    { mode: 0o755 },
  );
  const r = await runEngine([script], ["--db", "/tmp/m.db"], ["search", "q"], undefined, undefined, 5000);
  assert.deepEqual(r, ["--db", "/tmp/m.db", "search", "q"]);
});

test("runEngine surfaces the CLI's structured error (JSON on stdout, exit 1)", async () => {
  // The real CLI's contract for e.g. show on an unknown fact_id: exit 1
  // with {"error": ...} on stdout. The promise must RESOLVE with that
  // object, not reject with "Command failed".
  const r = await runEngine(["node", FAKE], ["--db", DB], ["show", "999"], undefined, undefined, 10_000);
  assert.ok(r && typeof (r as any).error === "string");
  assert.match((r as any).error, /999/);
});

test("callEngine returns {error} when the engine binary is missing", async () => {
  const r = await callEngine(["definitely-not-a-binary-xyz"], [], ["search", "q"]);
  assert.ok(r?.error);
});

test("runEngine rejects on timeout (hung engine)", async () => {
  await assert.rejects(
    runEngine(["sh", "-c", "sleep 30"], [], ["search", "q"], undefined, undefined, 200),
  );
});

// --- pure helpers ------------------------------------------------------------

test("messageText handles string content, text blocks, and images", () => {
  assert.equal(messageText({ content: "hello" }), "hello");
  assert.equal(
    messageText({ content: [{ type: "text", text: "a" }, { type: "image", data: "x", mimeType: "image/png" }, { type: "text", text: "b" }] }),
    "a b",
  );
  assert.equal(messageText({}), "");
  assert.equal(messageText(null), "");
});

test("freshUserEntries keeps only new user entries", () => {
  const entries = [
    userEntry("u1", "first message here"),
    entry("a1", { role: "assistant", content: [] }),
    userEntry("u2", "second message here"),
  ];
  assert.deepEqual(freshUserEntries(entries, new Set()).map((e) => e.id), ["u1", "u2"]);
  assert.deepEqual(freshUserEntries(entries, new Set(["u1"])).map((e) => e.id), ["u2"]);
  // Entries without ids are always fresh (they cannot be tracked).
  const noId = [{ type: "message", message: { role: "user", content: "x" } }];
  assert.equal(freshUserEntries(noId, new Set("u1" as never)).length, 1);
});

test("freshInjectionFacts caps and dedupes", () => {
  const rows = [
    { fact_id: 1, content: "a" },
    { fact_id: 2, content: "b" },
    { fact_id: 3, content: "c" },
  ];
  assert.deepEqual(freshInjectionFacts(rows, new Set(), 2).map((f) => f.fact_id), [1, 2]);
  assert.deepEqual(freshInjectionFacts(rows, new Set([1, 2]), 3).map((f) => f.fact_id), [3]);
});

test("skill fact helpers (id, dir, description)", () => {
  assert.equal(skillIdOf({ content: "alpha: does things", tags: "skill-id:alpha, skill-dir:/x" }), "alpha");
  assert.equal(skillIdOf({ content: "beta: does things" }), "beta");
  assert.equal(skillIdOf({ content: "no-colon-content", tags: "" }), "no-colon-content");
  assert.equal(skillDirOf({ tags: "skill-id:a, skill-dir:/skills/a" }), "/skills/a");
  assert.equal(skillDirOf({ tags: "skill-id:a" }), undefined);
  assert.equal(skillDescription("gamma: formats reports"), "formats reports");
  assert.equal(skillDescription("plain"), "plain");
});

test("truncateText cuts at a word boundary and marks the cut", () => {
  assert.equal(truncateText("short", 100), "short");
  const out = truncateText("one two three four five", 11);
  assert.equal(out, "one two…");
  // No word boundary within the limit: hard cut at the limit.
  assert.equal(truncateText("onelongword", 5), "onelo…");
});

test("renderSkillBlock renders id — description lines", () => {
  const text = renderSkillBlock(
    [
      { content: "alpha: memory recall, probe and related lookups", tags: "skill-id:alpha" },
      { content: "beta: memory add, update and remove writes", tags: "skill-id:beta" },
    ],
    "Skills relevant to this turn:",
  );
  assert.match(text, /^Skills relevant to this turn:\n- alpha — memory recall, probe and related lookups\n- beta — memory add, update and remove writes$/);
});

test("renderBrief: window marker, entity-linked note, skills lane", () => {
  const text = renderBrief(
    {
      facts: [{ fact_id: 1, content: "fact one" }, { fact_id: 2, content: "fact two" }],
      skills: [{ fact_id: 9, content: "alpha: memory recall, probe and related lookups", tags: "skill-id:alpha" }],
      total: 7,
      entity_only: 1,
      tokens: 42,
    } as any,
    "the query",
  );
  assert.match(text.split("\n")[0], /^brief: the query \(2 facts, ~42 tokens — 1 of 7 match, search has the rest; \+1 entity-linked\)$/);
  assert.match(text, /- \[1\] fact one/);
  assert.match(text, /skills:\n- alpha — memory recall, probe and related lookups/);
});

test("renderDrift: two-sided pack with echo markers and unbacked note", () => {
  const text = renderDrift(
    {
      anchor: "2026-01-01 00:00:00",
      tokens: 10,
      plan: {
        count: 2,
        total: 2,
        facts: [
          { fact_id: 2001, content: "plan claim one", support: { count: 2, best: 0.6 } },
          { fact_id: 2002, content: "plan claim two", support: null },
        ],
      },
      state: { count: 1, total: 1, facts: [{ fact_id: 1001, content: "state fact", created_at: "2026-01-02 00:00:00" }] },
      unbacked: [{ fact_id: 2002 }],
      note: "1 of 2 plan facts have no state echo",
    } as any,
    "AcmeWidget",
  );
  assert.match(text.split("\n")[0], /^drift: AcmeWidget \(anchor 2026-01-01 00:00:00; 2 of 2 plan, 1 of 1 state, ~10 tokens\)$/);
  assert.match(text, /- \[2001\] plan claim one \(backed ×2 @ 0\.6\)/);
  assert.match(text, /- \[2002\] plan claim two  \[unbacked\]/);
  assert.match(text, /- \[1001\] state fact \(2026-01-02 00:00:00\)/);
  assert.match(text, /unbacked: 1 of 2 plan facts have no state echo/);
});

test("renderMemorySection: cumulative facts + skills, empty is ''", () => {
  assert.equal(renderMemorySection([], []), "");
  const text = renderMemorySection(["- [1] a fact"], ["- alpha — desc"]);
  assert.match(text, /^Stored memory \(facts relevant this session;.*\):\n- \[1\] a fact\nskills \(ranked by trust;.*\):\n- alpha — desc$/);
  // Facts only.
  const factsOnly = renderMemorySection(["- [1] a fact"], []);
  assert.doesNotMatch(factsOnly, /skills/);
});

test("correctionCue matches only message-initial cues", () => {
  assert.equal(correctionCue("no, that's wrong"), "no");
  assert.equal(correctionCue("  Stop, do it differently"), "stop");
  assert.equal(correctionCue("Wrong, the port is 8443"), "wrong");
  assert.equal(correctionCue("that's not how it works"), "that's not");
  assert.equal(correctionCue("don't use bash for that"), "don't");
  assert.equal(correctionCue("never commit directly"), "never");
  assert.equal(correctionCue("instead use the CLI"), "instead");
  assert.equal(correctionCue("nope"), undefined);
  assert.equal(correctionCue("the answer is no, actually"), undefined);
  assert.equal(correctionCue("hello there"), undefined);
});

test("failedToolEntries: only isError tool results", () => {
  const entries = [
    toolResultEntry("e1", "tc1", "bash", "boom one", true),
    toolResultEntry("e2", "tc2", "read", "fine", false),
    toolResultEntry("e3", "tc3", "bash", "boom two", true),
    userEntry("e4", "a user message"),
  ];
  const failed = failedToolEntries(entries);
  assert.deepEqual(failed.map((f) => f.name), ["bash", "bash"]);
  assert.match(failed[0].error, /boom one/);
});

test("skillLoadNames: successful SKILL.md reads only", () => {
  const entries = [
    // successful load of alpha
    assistantReadEntry("e1", "tc1", `${SKILLS_DIR}/alpha/SKILL.md`),
    toolResultEntry("e2", "tc1", "read", "ALPHA SKILL BODY", false),
    // failed load of beta (excluded)
    assistantReadEntry("e3", "tc2", `${SKILLS_DIR}/beta/SKILL.md`),
    toolResultEntry("e4", "tc2", "read", "no such file", true),
    // a non-skill read (excluded)
    assistantReadEntry("e5", "tc3", "/some/other/file.txt"),
    toolResultEntry("e6", "tc3", "read", "content", false),
    // user/assistant text (ignored)
    userEntry("e7", "please read the alpha skill"),
  ];
  assert.deepEqual(skillLoadNames(entries), ["alpha"]);
});

test("skillSyncArgs builds --dir pairs", () => {
  assert.deepEqual(skillSyncArgs(["/a", "/b"]), ["skill-sync", "--dir", "/a", "--dir", "/b"]);
});

// --- loadPiOptions -----------------------------------------------------------

test("loadPiOptions: file options, env overrides, $HERMES_HOME expansion", () => {
  const cfg = join(tmp, "pi.json");
  writeFileSync(cfg, JSON.stringify({ db: "/cfg/db", injectTop: 7, skillDirs: ["$HERMES_HOME/skills"], injectPerTurn: false }));
  const oldHh = process.env.HERMES_HOME;
  process.env.HERMES_HOME = "/hh";
  try {
    const opts = loadPiOptions({ TIBERIUS_DB: "/env/db" } as NodeJS.ProcessEnv, cfg);
    assert.equal(opts.db, "/env/db"); // env wins over file
    assert.equal(opts.injectTop, 7);
    assert.equal(opts.injectPerTurn, false);
    assert.deepEqual(opts.skillDirs, ["/hh/skills"]);
  } finally {
    if (oldHh === undefined) delete process.env.HERMES_HOME;
    else process.env.HERMES_HOME = oldHh;
  }
});

test("loadPiOptions: malformed file degrades to defaults; env engine parses", () => {
  const cfg = join(tmp, "bad.json");
  writeFileSync(cfg, "{not json");
  const opts = loadPiOptions({ TIBERIUS_ENGINE: '["node","-m","x"]' } as NodeJS.ProcessEnv, cfg);
  assert.equal(opts.db, undefined);
  assert.deepEqual(opts.engine, ["node", "-m", "x"]);
});

// --- wiring: options unset (zero behavior change) -----------------------------

test("options unset: no skill surface, no section for an empty store, no stray calls", async () => {
  const { pi, cleanup } = wire();
  try {
    // No skill tools.
    assert.equal(pi.tools.length, 19);
    assert.ok(!pi.tools.some((t: any) => t.name === "memory_skill_search"));
    assert.ok(!pi.tools.some((t: any) => t.name === "memory_skill_load"));

    // resources_discover returns nothing.
    const res = await fire(pi, "resources_discover", { type: "resources_discover", cwd: tmp, reason: "startup" }, makeCtx());
    assert.equal(res, undefined);

    // session_start loads the directory handoff (docs/handoff.md) and asks
    // for a backup snapshot (docs/backup.md §Scheduled regime): two engine
    // calls even with no skill surface.
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    assert.deepEqual(calls("handoff"), [["handoff", "show", "--scope", tmp]]);
    await until(() => calls("backup-sweep").length === 1);

    // A user run against an empty store sets no section (the search runs,
    // finds nothing, and the section stays unset).
    const ev = userRunEvent("zzz qqq nothing matches");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(calls("search").length, 1);
    assert.deepEqual(ev.systemPromptOptions.sections, {});

    // A settled pass with no entries makes no calls beyond the backup sweep.
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([]));
    await until(() => calls("backup-sweep").length === 2);
    assert.equal(calls().length, 5); // handoff + sweep + search + cold-store stats probe + sweep
  } finally {
    cleanup();
  }
});

// --- wiring: per-run injection -------------------------------------------------

test("per-run injection: cumulative section, per-query dedupe, one-shot off", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    await until(() => calls("backup-sweep").length === 1); // fire-and-forget: wait for it
    assert.equal(calls().length, 2); // the handoff load + the backup sweep (no skills → nothing else)

    // Run 1: fresh query → search + first section.
    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.deepEqual(calls("search").at(-1), ["search", "memory preferences concise", "--exclude-category", "skill", "--top", "10"]);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\] user prefers concise answers about memory work/);

    // Run 2: same prompt → no new engine call, section unchanged.
    const before = calls().length;
    ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(calls().length, before);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);

    // Run 3: new query → new fact accumulates into the SAME section.
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.deepEqual(calls("search").at(-1), ["search", "database sqlite", "--exclude-category", "skill", "--top", "10"]);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1002\] project database is local SQLite/);
  } finally {
    cleanup();
  }
});

test("injectPerTurn: false — one-shot push on the first user run only", async () => {
  const { pi, cleanup } = wire({ injectPerTurn: false });
  try {
    let ev = userRunEvent("memory preferences");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.deepEqual(calls("search").at(-1), ["search", "memory preferences", "--exclude-category", "skill", "--top", "4"]);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);

    // Second run (different prompt): no search.
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(calls("search").length, 1);
  } finally {
    cleanup();
  }
});

// --- wiring: session-cap + cold-store signal --------------------------------

test("per-run injection: session cap bounds the cumulative section", async () => {
  const { pi, cleanup } = wire({ injectSessionCap: 1 });
  try {
    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);

    // Run 2: a new fact matches the search, but the section is at its cap.
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(calls("search").length, 2, "search still runs — the cap bounds injection, not recall");
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /\[1002\]/);
  } finally {
    cleanup();
  }
});

test("per-run injection: cold-store note on the first run, stable after", async () => {
  process.env.TIBERIUS_FAKE_TOTAL = "3";
  const { pi, cleanup } = wire();
  try {
    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(calls("stats").length, 1);
    assert.match(ev.systemPromptOptions.sections.tiberius, /^Store is new \(3 facts\)/);

    // Run 2: no fresh stats call; the note persists (append-only section).
    const before = calls("stats").length;
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(calls("stats").length, before);
    assert.match(ev.systemPromptOptions.sections.tiberius, /^Store is new \(3 facts\)/);
  } finally {
    delete process.env.TIBERIUS_FAKE_TOTAL;
    cleanup();
  }
});

test("per-run injection: mature store gets no cold note", async () => {
  const { pi, cleanup } = wire(); // fake stats total defaults to 42
  try {
    const ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /Store is new/);
  } finally {
    cleanup();
  }
});

// --- wiring: memory writes retract/replace the injected section line (LIA-1100)
//
// The section used to be append-only per session: a memory_update /
// supersede / remove of an already-injected fact left the stale line in the
// section for the rest of the session, so the model kept being sent the old
// content. The write tools now churn the line in place; pi re-renders the
// section from factLines on the next before_agent_start and diffs it into a
// patch message, so the correction reaches the model on the next run without
// disturbing the cached prefix of the unchanged lines.

test("factIdOfLine + applyFactChange: replace and retract section lines", () => {
  // factIdOfLine parses the injector's `- [<id>] ` prefix; the handoff/skill/
  // header lines are not fact lines (undefined).
  assert.equal(factIdOfLine("- [1001] user prefers concise answers"), 1001);
  assert.equal(factIdOfLine("- [42] some content \u26a0stale 5d"), 42);
  assert.equal(factIdOfLine("- alpha — a skill line"), undefined);
  assert.equal(factIdOfLine("- task: ship the AcmeWidget"), undefined);
  assert.equal(factIdOfLine("Stored memory (facts relevant this session):"), undefined);
  // Content that itself contains `- [123] ` later in the line does not shadow
  // the line's own id (the prefix is anchored at the start).
  assert.equal(factIdOfLine("- [7] see - [999] for details"), 7);

  const lines = ["- [1001] old content", "- [1002] other content"];
  // Replace in place (memory_update): the line keeps its position, new content.
  assert.equal(applyFactChange(lines, 1001, "new content"), true);
  assert.deepEqual(lines, ["- [1001] new content", "- [1002] other content"]);
  // Retract (remove/supersede/merge-from): the line is removed.
  assert.equal(applyFactChange(lines, 1002), true);
  assert.deepEqual(lines, ["- [1001] new content"]);
  // A miss (the fact was never injected) is a no-op returning false.
  assert.equal(applyFactChange(lines, 9999, "x"), false);
  assert.equal(applyFactChange(lines, 9999), false);
  assert.deepEqual(lines, ["- [1001] new content"]);
});

test("memory_update: the injected section line is replaced — the next run carries the new content", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());

    // Run 1: fact 1001 is injected into the section.
    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\] user prefers concise answers about memory work/);

    // The model corrects the fact mid-session.
    const update = pi.tools.find((t: any) => t.name === "memory_update");
    const r = await update.execute(
      "c1",
      { fact_id: 1001, content: "user prefers detailed answers about memory work" },
      undefined,
      undefined,
      makeCtx(),
    );
    assert.notEqual(r.isError, true);
    assert.deepEqual(calls("update").at(-1), ["update", "1001", "--content", "user prefers detailed answers about memory work"]);

    // Run 2 (same query → no new search; the section is re-rendered from
    // factLines): the stale line is gone, the corrected content is what the
    // model now gets.
    ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\] user prefers detailed answers about memory work/);
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /concise answers/);
  } finally {
    cleanup();
  }
});

test("memory_remove: the injected section line is retracted — the next run drops it", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());

    // Inject both facts (two distinct queries).
    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1002\]/);

    // Remove 1001: its line is retracted; 1002 stays in the section.
    const remove = pi.tools.find((t: any) => t.name === "memory_remove");
    await remove.execute("c1", { fact_id: 1001 }, undefined, undefined, makeCtx());

    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1002\]/);
  } finally {
    cleanup();
  }
});

test("memory_supersede: the stale fact's section line is retracted (the replacement joins on a later run)", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());

    // Inject both facts; 1001 stays in the section so it is never empty.
    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1002\] project database is local SQLite/);

    // Supersede 1002: the stale line is retracted. The replacement is a NEW
    // fact_id, which would join the section on a later run's search.
    const supersede = pi.tools.find((t: any) => t.name === "memory_supersede");
    await supersede.execute("c1", { fact_id: 1002, content: "project database is Postgres" }, undefined, undefined, makeCtx());

    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /project database is local SQLite/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
  } finally {
    cleanup();
  }
});

test("memory_merge: the folded-away fact's section line is retracted", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());

    let ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1002\]/);

    // Fold 1001 into 1002: the 'from' fact is deleted, so its line is retracted.
    const merge = pi.tools.find((t: any) => t.name === "memory_merge");
    await merge.execute("c1", { from_fact_id: 1001, into_fact_id: 1002 }, undefined, undefined, makeCtx());

    ev = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1002\]/);
  } finally {
    cleanup();
  }
});

test("memory_checkpoint: session defaults to the current session", async () => {
  const { pi, cleanup } = wire();
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_checkpoint");
    const r = await tool.execute("call1", { op: "set", facts: ["line one"] }, undefined, undefined, makeCtx("sess-42"));
    assert.equal(r.isError, false);
    assert.deepEqual(calls("checkpoint").at(-1), ["checkpoint", "set", "sess-42", "line one"]);

    // An explicit session still wins over the current one.
    const r2 = await tool.execute("call2", { op: "show", session: "other" }, undefined, undefined, makeCtx("sess-42"));
    assert.equal(r2.isError, false);
    assert.deepEqual(calls("checkpoint").at(-1), ["checkpoint", "show", "other"]);
  } finally {
    cleanup();
  }
});

// --- directory handoff (docs/handoff.md) ---------------------------------------

test("renderHandoffLines: age header + rows, empty when no rows", () => {
  assert.deepEqual(renderHandoffLines(null), []);
  assert.deepEqual(renderHandoffLines([]), []);
  const lines = renderHandoffLines([
    { content: "task: ship the AcmeWidget", age_days: 2 },
    { content: "next: write tests", age_days: 0, stale: true },
  ]);
  // The oldest row's age IS the handoff's age; per-row stale markers ride along.
  assert.equal(lines[0], "Directory handoff from earlier work in this directory (2d old) — verify before acting:");
  assert.equal(lines[1], "- task: ship the AcmeWidget");
  assert.equal(lines[2], "- next: write tests ⚠stale 0d");
  // A same-day handoff carries no age phrase.
  const fresh = renderHandoffLines([{ content: "task: x", age_days: 0 }]);
  assert.equal(fresh[0], "Directory handoff from earlier work in this directory — verify before acting:");
});

test("renderMemorySection: the handoff block leads the section", () => {
  const text = renderMemorySection(["- [1] a fact"], [], null, ["Directory handoff from earlier work in this directory:", "- task: x"]);
  assert.match(text, /^Directory handoff/);
  assert.ok(text.indexOf("Directory handoff") < text.indexOf("- [1] a fact"));
  // Without handoff lines the section is unchanged.
  assert.equal(renderMemorySection([], []), "");
});

test("handoff: session_start loads the directory handoff and the first run surfaces it", async () => {
  process.env.TIBERIUS_FAKE_HANDOFF = "task: ship the AcmeWidget\nnext: write tests";
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    assert.deepEqual(calls("handoff"), [["handoff", "show", "--scope", tmp]]);

    // The first user run surfaces the handoff at the TOP of the section —
    // without being asked (the task's close evidence, at unit level).
    const ev = userRunEvent("what was I doing");
    await fire(pi, "before_agent_start", ev, makeCtx());
    const section = ev.systemPromptOptions.sections.tiberius;
    assert.match(section, /^Directory handoff from earlier work in this directory \(2d old\) — verify before acting:/);
    assert.match(section, /- task: ship the AcmeWidget/);
    assert.match(section, /- next: write tests/);
    // The block leads: it comes before any recalled fact lines.
    assert.ok(section.indexOf("- task: ship the AcmeWidget") < (section.indexOf("- [1001]") === -1 ? Infinity : section.indexOf("- [1001]")));

    // Later runs keep the block (the section is re-rendered cumulative).
    const ev2 = userRunEvent("database sqlite");
    await fire(pi, "before_agent_start", ev2, makeCtx());
    assert.match(ev2.systemPromptOptions.sections.tiberius, /- task: ship the AcmeWidget/);
    // The load ran exactly once for the session.
    assert.equal(calls("handoff").length, 1);
  } finally {
    delete process.env.TIBERIUS_FAKE_HANDOFF;
    cleanup();
  }
});

test("handoff: a down engine skips the load — session start survives, no block", async () => {
  process.env.TIBERIUS_FAKE_HANDOFF = "task: ship the AcmeWidget";
  process.env.TIBERIUS_FAKE_FAIL = "handoff";
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    const ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /Directory handoff/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/); // the rest of the section works
  } finally {
    delete process.env.TIBERIUS_FAKE_HANDOFF;
    delete process.env.TIBERIUS_FAKE_FAIL;
    cleanup();
  }
});

test("backup sweep: session_start and agent_settled ask the engine for a snapshot", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    await until(() => calls("backup-sweep").length === 1);
    await fire(pi, "agent_settled", { type: "agent_settled" }, ctxWithEntries([]));
    await until(() => calls("backup-sweep").length === 2);
    // The trigger is the whole hook contract: the regime (age gate, dest,
    // rotation, lock) lives in the CLI — asserted by the Python suite.
    assert.deepEqual(calls("backup-sweep"), [["backup-sweep"], ["backup-sweep"]]);
  } finally {
    cleanup();
  }
  // With a dream queue configured, its path rides the child env
  // (TIBERIUS_DREAM_DB) so the queue joins the snapshot (the verb's design:
  // a backup is the store + the dream queue, docs/backup.md).
  const { pi: pi2, cleanup: cleanup2 } = wire({ dreamDb: DREAM_DB });
  try {
    await fire(pi2, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    await until(() => calls("backup-sweep").length === 1);
    assert.deepEqual(calls("backup-sweep"), [["backup-sweep"]]); // the path rides env, not the flag
    assert.equal(rawCalls("backup-sweep")[0].dreamDbEnv, DREAM_DB);
  } finally {
    cleanup2();
  }
});

test("backup sweep: a failing sweep never breaks session start, injection, or settle", async () => {
  process.env.TIBERIUS_FAKE_FAIL = "backup-sweep";
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    await until(() => calls("backup-sweep").length === 1);
    // The rest of the section works with the sweep down.
    const ev = userRunEvent("memory preferences concise");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /\[1001\]/);
    // Settle survives too (the delta passes run; the sweep failure is dbg-only).
    await fire(pi, "agent_settled", { type: "agent_settled" }, ctxWithEntries([]));
    await until(() => calls("backup-sweep").length === 2);
  } finally {
    delete process.env.TIBERIUS_FAKE_FAIL;
    cleanup();
  }
});

test("memory_handoff: ops argv, scope defaults to the session cwd", async () => {
  const { pi, cleanup } = wire();
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_handoff");
    const r = await tool.execute("call1", { op: "set", facts: ["task: ship it", "next: test it"] }, undefined, undefined, makeCtx());
    assert.equal(r.isError, false);
    assert.deepEqual(calls("handoff").at(-1), ["handoff", "set", "task: ship it", "next: test it", "--scope", tmp]);
    // An explicit scope wins over the session cwd.
    await tool.execute("call2", { op: "show", scope: "/somewhere/else" }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("handoff").at(-1), ["handoff", "show", "--scope", "/somewhere/else"]);
    await tool.execute("call3", { op: "clear" }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("handoff").at(-1), ["handoff", "clear", "--scope", tmp]);
  } finally {
    cleanup();
  }
});

test("session_shutdown: promotes the session's checkpoint to the directory handoff", async () => {
  const { pi, cleanup } = wire();
  try {
    await fire(pi, "session_shutdown", { type: "session_shutdown", reason: "quit" }, makeCtx("sess-7"));
    assert.deepEqual(calls("handoff"), [["handoff", "promote", "sess-7", "--scope", tmp]]);
  } finally {
    cleanup();
  }
});

// --- wiring: skill catalog ------------------------------------------------------

test("skillDirs: 21 tools, native indexing, sync + floor at session start", async () => {
  const { pi, cleanup } = wire({ skillDirs: [SKILLS_DIR], skillsFloor: 2, skillsTop: 3 });
  try {
    assert.equal(pi.tools.length, 21);
    assert.ok(pi.tools.some((t: any) => t.name === "memory_skill_search"));
    assert.ok(pi.tools.some((t: any) => t.name === "memory_skill_load"));

    // Native pi indexing: the dirs join the skill discovery.
    const res = await fire(pi, "resources_discover", { type: "resources_discover", cwd: tmp, reason: "startup" }, makeCtx());
    assert.deepEqual(res, { skillPaths: [SKILLS_DIR] });

    // Session start: skill-sync + the trust-floor list (top 2).
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());
    assert.deepEqual(calls("skill-sync"), [["skill-sync", "--dir", SKILLS_DIR]]);
    assert.deepEqual(calls("list"), [["list", "--category", "skill", "--top", "2"]]);
  } finally {
    cleanup();
  }
});

test("skillDirs: floor on first run, per-turn search, per-run dedupe", async () => {
  const { pi, cleanup } = wire({ skillDirs: [SKILLS_DIR], skillsFloor: 2, skillsTop: 3 });
  try {
    await fire(pi, "session_start", { type: "session_start", reason: "startup" }, makeCtx());

    // Run 1: floor (alpha, beta) is folded in; the per-run search finds
    // alpha again but it is already shown.
    let ev = userRunEvent("memory recall");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /- alpha — memory recall, probe and related lookups/);
    assert.match(ev.systemPromptOptions.sections.tiberius, /- beta — memory add, update and remove writes/);
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius, /- gamma/);

    // Run 2: a query matching gamma adds it to the cumulative section.
    ev = userRunEvent("formatting report markdown");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.match(ev.systemPromptOptions.sections.tiberius, /- gamma — formatting reports as markdown/);
    const searches = calls("search").filter((a) => a.includes("--category"));
    assert.deepEqual(searches.at(-1), ["search", "formatting report markdown", "--category", "skill", "--top", "3"]);

    // Run 3: same skill query → no new skill search (dedupe). The backup
    // sweep is fire-and-forget — excluded from the count, never raced.
    const before = nonSweep().length;
    ev = userRunEvent("formatting report markdown");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.equal(nonSweep().length, before);
    // ...and the section is unchanged (still carries gamma).
    assert.match(ev.systemPromptOptions.sections.tiberius, /- gamma/);
  } finally {
    cleanup();
  }
});

test("memory_skill_load: reads the SKILL.md body via the skill-dir tag", async () => {
  const { pi, cleanup } = wire({ skillDirs: [SKILLS_DIR] });
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_skill_load");
    const r = await tool.execute("call1", { name: "alpha" }, undefined, undefined, makeCtx());
    assert.match(r.content[0].text, /ALPHA SKILL BODY/);
    assert.equal(r.isError, undefined);

    // orphan: catalog row without a skill-dir tag.
    const r2 = await tool.execute("call2", { name: "orphan" }, undefined, undefined, makeCtx());
    assert.equal(r2.isError, true);
    assert.match(r2.content[0].text, /no skill-dir tag/);

    // not in the catalog.
    const r3 = await tool.execute("call3", { name: "nope" }, undefined, undefined, makeCtx());
    assert.equal(r3.isError, true);
    assert.match(r3.content[0].text, /not found in the catalog/);
  } finally {
    cleanup();
  }
});

test("memory_skill_search: catalog search returns ids + descriptions", async () => {
  const { pi, cleanup } = wire({ skillDirs: [SKILLS_DIR] });
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_skill_search");
    const r = await tool.execute("call1", { query: "formatting report markdown" }, undefined, undefined, makeCtx());
    const rows = JSON.parse(r.content[0].text);
    assert.equal(rows[0].id, "gamma");
    assert.equal(rows[0].description, "formatting reports as markdown");
  } finally {
    cleanup();
  }
});

test("memory_skill_load: bodies over the cap are truncated, not dumped", async () => {
  const { pi, cleanup } = wire({ skillDirs: [SKILLS_DIR] });
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_skill_load");
    const r = await tool.execute("call1", { name: "big" }, undefined, undefined, makeCtx());
    assert.ok(r.content[0].text.length <= SKILL_BODY_MAX + 20, `body should be capped at ~${SKILL_BODY_MAX}`);
    assert.match(r.content[0].text, /\[truncated\]/);
  } finally {
    cleanup();
  }
});

test("settled: skill usage feedback once per skill, failed reads excluded", async () => {
  const { pi, cleanup } = wire({ skillDirs: [SKILLS_DIR] });
  try {
    // Turn 1: a successful alpha load.
    let entries = [
      userEntry("e1", "please read the alpha skill for me"),
      assistantReadEntry("e2", "tc1", `${SKILLS_DIR}/alpha/SKILL.md`),
      toolResultEntry("e3", "tc1", "read", "ALPHA SKILL BODY", false),
    ];
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));
    assert.equal(calls("extract").length, 1); // the user message
    assert.deepEqual(calls("feedback"), [["feedback", "1", "helpful"]]); // alpha's fact_id

    // Turn 2: nothing new → no repeats (the fire-and-forget backup sweep is
    // excluded from the count — its own test covers it).
    const before = nonSweep().length;
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));
    assert.equal(nonSweep().length, before);

    // Turn 3: a FAILED beta load → no feedback for beta.
    entries = [
      ...entries,
      userEntry("e4", "now read the beta skill too"),
      assistantReadEntry("e5", "tc2", `${SKILLS_DIR}/beta/SKILL.md`),
      toolResultEntry("e6", "tc2", "read", "no such file", true),
    ];
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));
    assert.deepEqual(calls("feedback"), [["feedback", "1", "helpful"]]); // unchanged

    // Turn 4: a successful beta load → beta gets its one feedback.
    entries = [
      ...entries,
      userEntry("e7", "try beta again, it works now"),
      assistantReadEntry("e8", "tc3", `${SKILLS_DIR}/beta/SKILL.md`),
      toolResultEntry("e9", "tc3", "read", "BETA SKILL BODY", false),
    ];
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));
    assert.deepEqual(calls("feedback"), [
      ["feedback", "1", "helpful"],
      ["feedback", "2", "helpful"],
    ]);
  } finally {
    cleanup();
  }
});

// --- wiring: settled extraction -------------------------------------------------

test("settled: extraction delta (new user messages only, idempotent across settles)", async () => {
  const { pi, cleanup } = wire();
  try {
    const e1 = userEntry("e1", "I prefer concise answers for this project");
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([e1]));
    // The session cwd is stamped as the project facet (docs/project-facet.md);
    // the test tmpdir is not a checkout, so the basename stands.
    assert.deepEqual(calls("extract"), [["extract", "--origin", "pi", "--project", basename(tmp)]]);

    // Same entry again (re-settle, no new content): no second extract.
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([e1]));
    assert.equal(calls("extract").length, 1);

    // A new user message: the delta carries only what is new.
    const e2 = userEntry("e2", "the deploy target is the staging cluster");
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([e1, e2]));
    assert.equal(calls("extract").length, 2);
  } finally {
    cleanup();
  }
});

test("settled: broadExtract adds --broad to the extract call (off by default)", async () => {
  const { pi, cleanup } = wire({ broadExtract: true });
  try {
    const e1 = userEntry("e1", "The auth service is the one that handles JWT signing");
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([e1]));
    assert.deepEqual(calls("extract"), [["extract", "--origin", "pi", "--broad", "--project", basename(tmp)]]);
  } finally {
    cleanup();
  }
});

test("settled: extract telemetry — harvest count on stderr under TIBERIUS_PI_DEBUG (no-msg settle logs too)", async () => {
  const prevFlag = process.env.TIBERIUS_PI_DEBUG;
  process.env.TIBERIUS_PI_DEBUG = "1";
  const prevErr = console.error;
  const lines: string[] = [];
  console.error = (...a: unknown[]) => { lines.push(a.map(String).join(" ")); };
  try {
    const { pi, cleanup } = wire({ broadExtract: true });
    try {
      const e1 = userEntry("e1", "The auth service is the one that handles JWT signing");
      await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([e1]));
      assert.ok(
        lines.some((l) => /settle extract: 1 user msg\(s\) -> 1 added \(broad=on\)/.test(l)),
        `expected the settle extract telemetry line, got: ${JSON.stringify(lines)}`,
      );

      // Re-settle with no new user messages: the no-op branch is observable too —
      // this is what separates "ran, nothing to harvest" from "never ran".
      lines.length = 0;
      await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries([e1]));
      assert.ok(
        lines.some((l) => /settle: no fresh user messages to extract/.test(l)),
        `expected the no-msg settle line, got: ${JSON.stringify(lines)}`,
      );
    } finally {
      cleanup();
    }
  } finally {
    console.error = prevErr;
    if (prevFlag === undefined) delete process.env.TIBERIUS_PI_DEBUG;
    else process.env.TIBERIUS_PI_DEBUG = prevFlag;
  }
});

// --- wiring: dream marks ---------------------------------------------------------

test("dreamDb: salient failures become one mark per event type per session", async () => {
  const { pi, cleanup } = wire({ dreamDb: DREAM_DB });
  try {
    const entries = [
      userEntry("e1", "no, that's wrong — use the CLI, not the API"),
      assistantReadEntry("e2", "tc1", `${SKILLS_DIR}/alpha/SKILL.md`),
      toolResultEntry("e3", "tc1", "read", "ok", false),
      toolResultEntry("e4", "tc2", "bash", "boom: first failure", true),
      toolResultEntry("e5", "tc3", "bash", "boom: second failure", true),
    ];
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));

    const marks = calls("dream");
    assert.equal(marks.length, 2);
    for (const m of marks) {
      assert.equal(m[1], "mark");
      const flag = (name: string) => m[m.indexOf(name) + 1];
      assert.equal(flag("--source"), "pi");
      assert.equal(flag("--session"), "sess-1");
      assert.equal(flag("--turn"), "e5"); // last entry id = the turn id
    }
    // The dream path rides the child env (TIBERIUS_DREAM_DB), never a
    // subcommand-level flag — argparse refuses --dream-db after the verb.
    for (const m of rawCalls("dream")) {
      assert.equal(m.dreamDbEnv, DREAM_DB);
    }
    const events = marks.map((m) => m[m.indexOf("--event") + 1]).sort();
    assert.deepEqual(events, ["repeated_tool_error", "user_correction"]);

    // Re-settle with no new entries: no further marks (dedupe). The backup
    // sweep is fire-and-forget — excluded from the count.
    const before = nonSweep().length;
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));
    assert.equal(nonSweep().length, before);
  } finally {
    cleanup();
  }
});

test("dreamDb unset: the same salient transcript makes no dream calls", async () => {
  const { pi, cleanup } = wire();
  try {
    const entries = [
      userEntry("e1", "no, that's wrong — use the CLI"),
      toolResultEntry("e2", "tc2", "bash", "boom: first failure", true),
      toolResultEntry("e3", "tc3", "bash", "boom: second failure", true),
    ];
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, ctxWithEntries(entries));
    assert.equal(calls("dream").length, 0);
    assert.equal(calls("extract").length, 1); // extraction still runs
  } finally {
    cleanup();
  }
});

// --- wiring: tools -----------------------------------------------------------------

test("memory_search: rows, filters, and structured engine errors", async () => {
  const { pi, cleanup } = wire();
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_search");
    const r = await tool.execute("c1", { query: "memory preferences" }, undefined, undefined, makeCtx());
    const rows = JSON.parse(r.content[0].text);
    assert.equal(rows[0].id, 1001);
    assert.deepEqual(calls("search").at(-1), ["search", "memory preferences", "--top", "5"]);

    // Filters forwarded.
    await tool.execute("c2", { query: "q", top: 3, since: "7d", categories: ["project"], exclude_category: "skill" }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("search").at(-1), ["search", "q", "--categories", "project", "--exclude-category", "skill", "--since", "7d", "--top", "3"]);

    // Structured engine error → isError + the JSON error.
    process.env.TIBERIUS_FAKE_FAIL = "search";
    try {
      const r2 = await tool.execute("c3", { query: "anything" }, undefined, undefined, makeCtx());
      assert.equal(r2.isError, true);
      assert.match(r2.content[0].text, /fake engine failure/);
    } finally {
      delete process.env.TIBERIUS_FAKE_FAIL;
    }
  } finally {
    cleanup();
  }
});

test("memory_brief and memory_drift: rendered blocks, marks shown facts", async () => {
  const { pi, cleanup } = wire();
  try {
    const brief = pi.tools.find((t: any) => t.name === "memory_brief");
    const r = await brief.execute("c1", { query: "memory" }, undefined, undefined, makeCtx());
    assert.match(r.content[0].text, /^brief: memory \(/);
    assert.match(r.content[0].text, /- \[1001\] user prefers concise answers about memory work/);

    const drift = pi.tools.find((t: any) => t.name === "memory_drift");
    const r2 = await drift.execute("c2", { project: "AcmeWidget" }, undefined, undefined, makeCtx());
    assert.match(r2.content[0].text, /^drift: AcmeWidget \(/);
    assert.match(r2.content[0].text, /\[unbacked\]/);

    // The shown facts are marked: the next user run does not re-inject them.
    const ev = userRunEvent("memory preferences");
    await fire(pi, "before_agent_start", ev, makeCtx());
    assert.doesNotMatch(ev.systemPromptOptions.sections.tiberius ?? "", /\[1001\]/);
  } finally {
    cleanup();
  }
});

test("memory_add / memory_supersede: --origin pi is stamped", async () => {
  const { pi, cleanup } = wire();
  try {
    const add = pi.tools.find((t: any) => t.name === "memory_add");
    await add.execute("c1", { content: "the user prefers tabs", category: "user_pref" }, undefined, undefined, makeCtx());
    // The session cwd is stamped as the project facet (docs/project-facet.md);
    // the test tmpdir is not a checkout, so the basename stands.
    assert.deepEqual(calls("add").at(-1), ["add", "the user prefers tabs", "--category", "user_pref", "--origin", "pi", "--project", basename(tmp)]);

    const sup = pi.tools.find((t: any) => t.name === "memory_supersede");
    await sup.execute("c2", { fact_id: 1001, content: "the user now prefers spaces" }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("supersede").at(-1), ["supersede", "1001", "the user now prefers spaces", "--origin", "pi"]);

    const batch = pi.tools.find((t: any) => t.name === "memory_add_batch");
    const r = await batch.execute("c3", { facts: ["fact one", "fact two"] }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("add-batch").at(-1), ["add-batch", "--origin", "pi", "--project", basename(tmp)]);
    assert.equal(JSON.parse(r.content[0].text).added, 2);
  } finally {
    cleanup();
  }
});

test("project facet: --project from the session cwd — git remote owner/name, none without a cwd", async () => {
  const { pi, cleanup } = wire();
  try {
    // A checkout with an origin remote: the facet is the remote's owner/name
    // (https form here; the SSH form is covered by the opencode suite's twin
    // test). Write-time only — reads never infer the facet (docs/project-facet.md).
    const repo = mkdtempSync(join(tmpdir(), "tiberius-pi-facet-"));
    execFileSync("git", ["init", "-q", repo]);
    execFileSync("git", ["-C", repo, "remote", "add", "origin", "https://github.com/acme/widgets.git"]);
    const repoCtx = makeCtx();
    repoCtx.cwd = repo;

    const add = pi.tools.find((t: any) => t.name === "memory_add");
    await add.execute("c1", { content: "a faceted fact" }, undefined, undefined, repoCtx);
    assert.deepEqual(calls("add").at(-1), ["add", "a faceted fact", "--origin", "pi", "--project", "acme/widgets"]);

    const batch = pi.tools.find((t: any) => t.name === "memory_add_batch");
    await batch.execute("c2", { facts: ["faceted batch one"] }, undefined, undefined, repoCtx);
    assert.deepEqual(calls("add-batch").at(-1), ["add-batch", "--origin", "pi", "--project", "acme/widgets"]);

    // The settled-turn extract stamps the facet too.
    const e1 = userEntry("e1", "the faceted extraction fact");
    const extCtx = ctxWithEntries([e1]);
    extCtx.cwd = repo;
    await fire(pi, "agent_settled", { type: "agent_settled", aborted: false }, extCtx);
    assert.deepEqual(calls("extract").at(-1), ["extract", "--origin", "pi", "--project", "acme/widgets"]);

    // No cwd: the write carries no facet.
    const bareCtx = makeCtx();
    bareCtx.cwd = "";
    await add.execute("c3", { content: "an unfaceted fact" }, undefined, undefined, bareCtx);
    assert.deepEqual(calls("add").at(-1), ["add", "an unfaceted fact", "--origin", "pi"]);
  } finally {
    cleanup();
  }
});

test("memory_feedback: single and batch ids, validation errors", async () => {
  const { pi, cleanup } = wire();
  try {
    const tool = pi.tools.find((t: any) => t.name === "memory_feedback");
    await tool.execute("c1", { fact_id: 1001, rating: "helpful" }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("feedback").at(-1), ["feedback", "1001", "helpful"]);

    await tool.execute("c2", { fact_ids: [1, 2, 3], rating: "unhelpful" }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("feedback").at(-1), ["feedback", "1,2,3", "unhelpful"]);

    const bad = await tool.execute("c3", { fact_id: 1, fact_ids: [2], rating: "helpful" }, undefined, undefined, makeCtx());
    assert.equal(bad.isError, true);
    assert.match(bad.content[0].text, /not both/);
  } finally {
    cleanup();
  }
});

test("memory_show / memory_probe / memory_entities / memory_stats: pass-through contracts", async () => {
  const { pi, cleanup } = wire();
  try {
    const show = pi.tools.find((t: any) => t.name === "memory_show");
    const r1 = await show.execute("c1", { fact_id: 1001 }, undefined, undefined, makeCtx());
    assert.match(r1.content[0].text, /user prefers concise answers/);
    const miss = await show.execute("c2", { fact_id: 999 }, undefined, undefined, makeCtx());
    assert.equal(miss.isError, true);

    const probe = pi.tools.find((t: any) => t.name === "memory_probe");
    const r2 = await probe.execute("c3", { entities: ["Alice", "Bob"] }, undefined, undefined, makeCtx());
    assert.deepEqual(calls("probe").at(-1), ["probe", "Alice", "Bob"]);
    assert.equal(JSON.parse(r2.content[0].text).length, 2);
    const noEntity = await probe.execute("c4", {}, undefined, undefined, makeCtx());
    assert.equal(noEntity.isError, true);

    const entities = pi.tools.find((t: any) => t.name === "memory_entities");
    const r3 = await entities.execute("c5", {}, undefined, undefined, makeCtx());
    assert.equal(JSON.parse(r3.content[0].text)[0].name, "AcmeWidget");

    const stats = pi.tools.find((t: any) => t.name === "memory_stats");
    const r4 = await stats.execute("c6", {}, undefined, undefined, makeCtx());
    assert.equal(JSON.parse(r4.content[0].text).total, 42);
  } finally {
    cleanup();
  }
});

// --- shutdown -----------------------------------------------------------------------

test("session_shutdown kills in-flight engine children", async () => {
  const { pi, cleanup } = wire();
  try {
    // A long-running engine child, started directly (not awaited).
    const pending = runEngine(["sh", "-c", "sleep 30"], ["--db", DB], ["search", "x"], undefined, undefined, 60_000);
    const settled = pending.catch(() => {}); // avoid unhandled rejection
    // Give the child a tick to spawn.
    await new Promise((r) => setTimeout(r, 50));
    assert.equal(activeChildren.size, 1);

    await fire(pi, "session_shutdown", { type: "session_shutdown", reason: "quit" }, makeCtx());
    assert.equal(activeChildren.size, 0);
    await settled; // the kill resolves the pending call
  } finally {
    cleanup();
  }
});

test("ageMarker annotates stale rows only", () => {
  assert.equal(ageMarker({ stale: true, age_days: 42 }), " ⚠stale 42d");
  assert.equal(ageMarker({ age_days: 42 }), "");            // age shown, not stale
  assert.equal(ageMarker({ stale: true }), "");             // no age -> no marker
  assert.equal(ageMarker({ fact_id: 1, content: "x" }), ""); // fresh/legacy row
  assert.equal(ageMarker(null), "");
});
