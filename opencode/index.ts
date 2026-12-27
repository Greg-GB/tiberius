/**
 * tiberius — local memory for OpenCode (native V2 plugin).
 *
 * Wraps the tiberius Python engine (this repo) in a local subprocess — one
 * implementation of the memory heuristics, not a port. No network: the engine
 * runs in this container against a local SQLite file.
 *
 * Runtime-verified against live OpenCode 2.0.28 (2026-10-26): the recall and
 * store tools, context injection, and session-end extraction observed working
 * end-to-end (the update/remove/list tools were live-smoked 2026-10-27).
 *
 * opencode.json:
 *   { "plugins": [{ "package": "file:///opt/tiberius/opencode",
 *                   "options": { "db": "/opt/tiberius/memory.db" } }] }
 *
 * Options:
 *   db        SQLite path (default ~/.tiberius/memory.db inside the container)
 *   engine    argv for the engine (default ["python3", "-m", "tiberius.cli"])
 *   pythonpath  PYTHONPATH for the engine (default: none — the engine inherits
 *               the container's PYTHONPATH; set it to the repo parent so
 *               `python3 -m tiberius.cli` resolves)
 *   injectTop   facts injected into the system prompt at session start (default 4)
 *   injectPerTurn  per-turn injection (default true): each new user message is
 *               searched and newly relevant facts are injected, deduped per
 *               session — query-conditioned recall, matching the Hermes
 *               provider's per-turn prefetch. Set false for one-shot
 *               session-start injection.
 *   skillDirs   directories of <skill-name>/SKILL.md subdirs (skill catalog).
 *               If set: skill-sync at session start, a trust-floor skill block
 *               at session start, a per-turn ranked skill search, and two new
 *               tools (memory_skill_search / memory_skill_load). Unset: zero
 *               behavior change (no skill calls, no skill block, no tools).
 *   skillsTop   per-turn skill search top-k (default 3, when skillDirs set)
 *   skillsFloor  session-start skill block top-N by trust (default 2, when
 *               skillDirs set)
 *   dreamDb      dream-mark store path (docs/dreaming.md): the per-turn
 *               handler records one mark per salient failure (two or more
 *               failed tool calls in the turn, a user correction) in the
 *               engine's dream queue — a dedicated SQLite file managed by the
 *               CLI's `dream` verbs, never the memory store, never loose
 *               files on disk — for the offline dream pass to drain. A
 *               $HERMES_HOME placeholder in the path is expanded from the
 *               environment (the provider's own path convention). Unset: no
 *               marks (the feature is inert).
 *
 * What it does:
 *   - tools: memory_search / memory_brief / memory_drift / memory_probe /
 *     memory_show / memory_entities / memory_related / memory_reason /
 *     memory_add / memory_add_batch / memory_feedback / memory_update /
 *     memory_remove / memory_list / memory_stats / memory_checkpoint /
 *     memory_handoff (same operation surface as the Hermes provider — see
 *     skills/tiberius-usage/SKILL.md), plus, with skillDirs:
 *     memory_skill_search (escape hatch past the per-turn top-k) and
 *     memory_skill_load (SKILL.md body for skills the built-in skill tool
 *     does not index — verified 2026-10-27: it rejects unindexed ids)
 *   - context hook: by default, every new user message is searched and only
 *     not-yet-shown facts are injected into the system prompt (query-conditioned
 *     recall, matching the Hermes provider); injectPerTurn: false reverts to a
 *     one-shot push on the session's first model call — recall that does not
 *     depend on the agent remembering to call the tools
 *   - directory handoff (docs/handoff.md): the first dispatch per session
 *     loads the session directory's active handoff — the previous session's
 *     structured state — and pushes it into the system prompt without being
 *     asked; a checkpoint set through memory_checkpoint is promoted to the
 *     directory's handoff when the turn completes (OpenCode has no
 *     session-shutdown hook; the completed-turn event is the closest
 *     surface, and promoting as soon as the turn ends also survives a crash)
 *   - skill catalog (skillDirs, docs/skill-retrieval.md §3): skills are stored
 *     as category-'skill' facts by skill-sync; the session-start block keeps
 *     proven workhorses (top-N by trust) visible, the per-turn block puts the
 *     skills relevant to THIS turn first, and usage feeds back into trust
 *   - event: on session.execution.succeeded, regex-extracts statements from user messages
 *     and, for skills loaded during the session (dedicated transcript skill
 *     messages for built-in loads; completed memory_skill_load tool parts),
 *     records `feedback helpful` once per skill — the learned-ranking signal
 *   - event: on a completed turn, marks salient failures for the offline dream
 *     pass (docs/dreaming.md): one mark per event type per session in the
 *     engine's dream queue — two or more failed tool calls in the turn, a new
 *     user message starting with a correction cue. An engine call
 *     (`dream mark`), best-effort, never breaks the turn
 *
 * Memory must never break model dispatch — every engine call is caught and
 * swallowed. (Per-turn injection is the default, so memory added mid-session
 * is picked up on the next turn; injectPerTurn: false reverts to the one-shot
 * session-start behavior.)
 */
import { execFile, type ChildProcess } from "node:child_process";
import { readFileSync } from "node:fs";
import { basename, join } from "node:path";
import { Plugin } from "@opencode/plugin";

type Options = {
  db?: string;
  engine?: string[];
  pythonpath?: string;
  injectTop?: number;
  injectPerTurn?: boolean;
  skillDirs?: string[];
  skillsTop?: number;
  skillsFloor?: number;
  dreamDb?: string;
};

type EngineResult = { results?: { fact_id: number; content: string; category?: string; trust_score?: number; tags?: string }[]; [k: string]: unknown; error?: string };

// Engine calls are local and fast (~100-300ms for the Python start). The
// timeout exists so a hung subprocess (locked DB, wedged filesystem) can
// never hang the model: the context hook AWAITS one of these calls before
// every session's first dispatch, and tool calls await one per invocation.
const ENGINE_TIMEOUT_MS = 30_000;

// Engine children in flight, so plugin teardown (hot reload / server shutdown)
// can kill them instead of leaking orphaned python processes mid-write.
const activeChildren = new Set<ChildProcess>();

export function runEngine(engine: string[], baseArgs: string[], args: string[], input?: string, envOverride?: Record<string, string>, timeoutMs: number = ENGINE_TIMEOUT_MS): Promise<EngineResult | null> {
  return new Promise((resolveP, rejectP) => {
    const child = execFile(engine[0], [...engine.slice(1), ...baseArgs, ...args], {
      env: envOverride ? { ...process.env, ...envOverride } : process.env,
      maxBuffer: 10 * 1024 * 1024,
      timeout: timeoutMs,
    }, (err, stdout) => {
      activeChildren.delete(child);
      if (err) {
        // The CLI's error contract is JSON on stdout with exit 1 (e.g.
        // feedback on an unknown fact_id → {"error": "fact_id 999 not found"}).
        // When the engine reported structure, surface it instead of the raw
        // "Command failed" error.
        try {
          const reported: unknown = JSON.parse(stdout || "null");
          if (reported !== null && typeof reported === "object") { resolveP(reported as EngineResult); return; }
        } catch { /* not structured — report the spawn/exit error as-is */ }
        rejectP(err);
        return;
      }
      try { resolveP(JSON.parse(stdout || "null")); } catch (e) { rejectP(e); }
    });
    activeChildren.add(child);
    // `extract` feeds its message list on stdin — without writing it and
    // closing the stream the CLI blocks forever on stdin.read() and the
    // event loop wedges. (Not via the `input` option: @types/node doesn't
    // declare it on ExecFileOptions.)
    if (input !== undefined && child.stdin) {
      child.stdin.on("error", () => {}); // EPIPE if the engine exits before reading (e.g. argparse error)
      child.stdin.write(input);
      child.stdin.end();
    }
  });
}

// Safe wrapper for tool executes: an engine failure becomes a consistent
// {"error": ...} result the model can read, never a thrown raw Node error.
// (Memory outages must degrade the answer, not crash the turn.)
export async function callEngine(engine: string[], baseArgs: string[], args: string[], input?: string, envOverride?: Record<string, string>): Promise<EngineResult | null> {
  try {
    return await runEngine(engine, baseArgs, args, input, envOverride);
  } catch (e) {
    return { error: e instanceof Error ? e.message : String(e) };
  }
}

// Project facet (docs/project-facet.md): which project a write belongs to —
// the git remote's owner/name when the directory is a checkout with an
// origin remote, else the directory's basename. Resolved once per directory
// (a session's cwd does not move within it) and stamped on writes; reads
// never infer it — the facet is caller-provided at write time, and recall
// scoping stays an explicit filter (--project / --exclude-project).
const projectByDir = new Map<string, string>();

export async function resolveProject(dir: string): Promise<string | undefined> {
  if (!dir) return undefined;
  const cached = projectByDir.get(dir);
  if (cached) return cached;
  let project = "";
  try {
    const url = await new Promise<string>((resolve, reject) => {
      execFile("git", ["-C", dir, "remote", "get-url", "origin"], { timeout: 5_000 },
        (err, stdout) => (err ? reject(err) : resolve(String(stdout))));
    });
    // https://host/owner/name(.git) and git@host:owner/name(.git) both reduce
    // to the last two path segments once the .git suffix and trailing slash
    // are stripped.
    const parts = url.trim().replace(/\.git$/, "").replace(/\/+$/, "").split(/[/:]/).filter(Boolean);
    if (parts.length >= 2) project = `${parts[parts.length - 2]}/${parts[parts.length - 1]}`;
  } catch { /* not a checkout, no origin remote, or no git — the basename stands */ }
  if (!project) project = basename(dir);
  projectByDir.set(dir, project);
  return project;
}

export function messageText(m: unknown): string {
  const msg = m as any;
  if (typeof msg?.text === "string") return msg.text;
  // V2 context hooks deliver provider-shaped messages: { role, content: [{ type: "text", text }] }
  // (ctx.session.context() uses { type, text } — both handled).
  const parts = Array.isArray(msg?.parts) ? msg.parts : Array.isArray(msg?.content) ? msg.content : undefined;
  if (Array.isArray(parts)) return parts.filter((p: any) => p?.type === "text").map((p: any) => p.text ?? "").join(" ");
  return "";
}

export function freshUserMsgs(userMsgs: any[], seen: Set<string>): any[] {
  // Id-less messages can't be tracked, so they stay "fresh" (old behavior).
  return userMsgs.filter((m) => typeof m.id !== "string" || !seen.has(m.id));
}

// Per-turn injection dedupe: facts already shown to this session are not
// re-pushed, and at most `cap` new facts go in per turn (keeps the system
// prompt lean).
export function freshInjectionFacts<T extends { fact_id: number }>(results: T[], seen: Set<number>, cap: number): T[] {
  return results.filter((f) => !seen.has(f.fact_id)).slice(0, cap);
}

// --- skill catalog (Phase 2, docs/skill-retrieval.md §3) ---------------------
// Skill facts are category-'skill' rows written by `skill-sync`: content
// '<name>: <description>', tags 'skill-id:<name>, skill-dir:<abs path>, ...'.

// Display cap for skill descriptions in injected blocks (~120 chars per the
// design doc) and for memory_skill_load bodies (SKILL.md files are small;
// 32KB is far beyond any real one — the cap exists so a pathological body
// can never blow up the system prompt).
export const SKILL_DESC_LIMIT = 120;
export const SKILL_BODY_MAX = 32_000;

export function skillSyncArgs(dirs: string[]): string[] {
  const args = ["skill-sync"];
  for (const d of dirs) args.push("--dir", d);
  return args;
}

// The skill id from a skill fact: the skill-id tag is authoritative (it is
// what skill-sync wrote and what the built-in skill tool / memory_skill_load
// need); fall back to the content prefix.
export function skillIdOf(f: { content: string; tags?: string }): string {
  const tagged = (f.tags ?? "").split(",").map((t) => t.trim()).find((t) => t.startsWith("skill-id:"));
  if (tagged) return tagged.slice("skill-id:".length);
  const i = f.content.indexOf(":");
  return (i > 0 ? f.content.slice(0, i) : f.content).trim();
}

export function skillDirOf(f: { tags?: string }): string | undefined {
  const tagged = (f.tags ?? "").split(",").map((t) => t.trim()).find((t) => t.startsWith("skill-dir:"));
  return tagged ? tagged.slice("skill-dir:".length) : undefined;
}

// '<name>: <description>' -> '<description>' (whole content if no prefix).
export function skillDescription(content: string): string {
  const i = content.indexOf(":");
  return (i > 0 ? content.slice(i + 1) : content).trim();
}

export function truncateText(s: string, limit: number): string {
  if (s.length <= limit) return s;
  const cut = s.slice(0, limit);
  const sp = cut.lastIndexOf(" ");
  return (sp > 0 ? cut.slice(0, sp) : cut).trimEnd() + "…";
}

/** Staleness marker (docs/staleness.md): rows carry age_days always and stale=true
 *  only past the store's configured threshold. Annotation only — never re-orders. */
export function ageMarker(f: unknown): string {
  const o = f as { stale?: boolean; age_days?: number } | null | undefined;
  return o && o.stale && typeof o.age_days === "number" ? ` ⚠stale ${o.age_days}d` : "";
}

export function renderSkillBlock(rows: { content: string; tags?: string }[], header: string): string {
  return `${header}\n${rows
    .map((f) => `- ${skillIdOf(f)} — ${truncateText(skillDescription(f.content), SKILL_DESC_LIMIT)}`)
    .join("\n")}`;
}

// The directory-handoff block (docs/handoff.md): the previous session's
// structured state, loaded on the session's first dispatch. Age is annotation
// only — the decision was "age marker, no TTL": the reader sees how old the
// handoff is and decides whether it still applies.
export function renderHandoffBlock(
  rows: { content: string; age_days?: number; stale?: boolean }[],
): string {
  const ages = rows.map((r) => (typeof r.age_days === "number" ? r.age_days : 0));
  const oldest = Math.max(...ages); // the oldest row's age IS the handoff's age
  const header = `Directory handoff from earlier work in this directory${oldest > 0 ? ` (${oldest}d old)` : ""} — verify before acting:`;
  return `${header}\n${rows.map((r) => `- ${r.content}${ageMarker(r)}`).join("\n")}`;
}

// memory_brief output (docs/brief.md §2): the compact block, not JSON — the
// block is what the model consumes, and its size is what the budget bounds.
// Header: window marker with the same semantics as the prefetch counter
// ("K of M match, search has the rest" when the pool exceeds the shown
// pool-sourced facts) and the entity-linked count when probe added facts.
export function renderBrief(r: EngineResult, query: string): string {
  const facts = (r.facts ?? []) as { fact_id: number; content: string }[];
  const skills = (r.skills ?? []) as { fact_id: number; content: string; tags?: string }[];
  const total = typeof r.total === "number" ? r.total : facts.length;
  const entityOnly = typeof r.entity_only === "number" ? r.entity_only : 0;
  const tokens = typeof r.tokens === "number" ? r.tokens : 0;
  const poolShown = Math.max(0, facts.length - entityOnly);
  let header = `brief: ${query} (${facts.length} fact${facts.length === 1 ? "" : "s"}, ~${tokens} tokens`;
  if (total > poolShown) header += ` — ${poolShown} of ${total} match, search has the rest`;
  if (entityOnly > 0) header += `; +${entityOnly} entity-linked`;
  header += ")";
  const lines = [header, ...facts.map((f) => `- [${f.fact_id}] ${f.content}${ageMarker(f)}`)];
  if (skills.length) {
    lines.push("skills:", ...skills.map((f) => `- ${skillIdOf(f)} — ${truncateText(skillDescription(f.content), SKILL_DESC_LIMIT)}`));
  }
  return lines.join("\n");
}

// memory_drift output (docs/drift.md §2): the two-sided block, not JSON — the
// model consumes, and its size is what the budget bounds. Header: anchor +
// window totals per side (k of N) + token estimate. Plan lines carry the echo
// marker (backed ×N @ S) or [unbacked]; state lines carry created_at (recency
// is meaningful on the state side). The trailing unbacked line is the
// supplemental note — absent when the field is (the whole field is omitted
// when empty).
export function renderDrift(r: EngineResult, project: string): string {
  const plan = (r.plan ?? {}) as { count: number; total: number; facts: { fact_id: number; content: string; support: { count: number; best: number } | null }[] };
  const state = (r.state ?? {}) as { count: number; total: number; facts: { fact_id: number; content: string; created_at?: string }[] };
  const tokens = typeof r.tokens === "number" ? r.tokens : 0;
  const lines = [
    `drift: ${project} (anchor ${r.anchor ?? "?"}; ${plan.count} of ${plan.total} plan, ${state.count} of ${state.total} state, ~${tokens} tokens)`,
    "plan:",
    ...plan.facts.map((f) =>
      f.support
        ? `- [${f.fact_id}] ${f.content} (backed ×${f.support.count} @ ${f.support.best})`
        : `- [${f.fact_id}] ${f.content}  [unbacked]`),
    "state:",
    ...state.facts.map((f) => `- [${f.fact_id}] ${f.content}${f.created_at ? ` (${f.created_at})` : ""}`),
  ];
  const unbacked = (r.unbacked ?? []) as unknown[];
  if (unbacked.length && typeof r.note === "string") lines.push(`unbacked: ${r.note}`);
  return lines.join("\n");
}

// Skill-load signals in a session transcript (for the usage-feedback loop).
// Two shapes, verified against @opencode/client types (SessionMessageSkill,
// SessionMessageAssistantTool):
//   1. Built-in skill tool: a successful load is recorded as its own transcript
//      message { type: "skill", skill, name, text } — success-only, so it is
//      exactly the "was loaded" signal (a failed load leaves no such message).
//   2. memory_skill_load (BYO catalog): an assistant content part
//      { type: "tool", name: "memory_skill_load", state: { status, input } };
//      completed loads only — a failed read was not useful.
// Returns skill ids, possibly duplicated (the caller dedupes).
export function skillLoadNames(msgs: unknown[]): string[] {
  const names: string[] = [];
  for (const m of msgs) {
    const msg = m as any;
    if (!msg || typeof msg !== "object") continue;
    if (msg.type === "skill") {
      const n = typeof msg.name === "string" ? msg.name : typeof msg.skill === "string" ? msg.skill : "";
      if (n) names.push(n);
      continue;
    }
    const parts = Array.isArray(msg.content) ? msg.content : Array.isArray(msg.parts) ? msg.parts : undefined;
    if (!Array.isArray(parts)) continue;
    for (const p of parts) {
      const part = p as any;
      if (part?.type !== "tool" || part?.state?.status !== "completed") continue;
      const n = part.name === "memory_skill_load" ? part.state.input?.name : part.name === "skill" ? part.state.input?.id : undefined;
      if (typeof n === "string" && n) names.push(n);
    }
  }
  return names;
}

// --- dream marks (docs/dreaming.md) -----------------------------------------
// The offline dream pass consolidates salient failures against the transcript:
// the per-turn handler records ONE mark per event type per session in the
// engine's dream queue (a dedicated SQLite file the CLI's `dream` verbs
// manage — not the memory store, not loose files on disk), drained by the
// nightly sweep. Both opencode triggers are readable from the transcript the
// handler already fetches; the mark is an engine call (`dream mark`) — the
// same subprocess path as every other plugin I/O:
//   repeated_tool_error — >= 2 failed tool calls in the turn that just
//     completed (a single hiccup is noise; repetition is the pattern)
//   user_correction — a NEW user message that STARTS with a correction cue

// The correction cues (spec: "Opencode mark triggers"): the message must
// start with one of them — case-insensitive, word boundary ("nope"/"not" are
// not cues; "no, that's wrong" is; a cue mid-message is not a cue).
const CORRECTION_CUES = /^\s*(no|stop|wrong|that's not|don't|never|instead)\b/i;

export function correctionCue(text: string): string | undefined {
  const m = CORRECTION_CUES.exec(text);
  return m ? m[1].toLowerCase() : undefined;
}

// Failed tool calls anywhere in a transcript (the same message-part walk as
// skillLoadNames): the tool name + the error text (ToolStateError.error).
// Callers scope to the turn; this scans what it is given.
export function failedToolParts(msgs: unknown[]): { name: string; error: string }[] {
  const out: { name: string; error: string }[] = [];
  for (const m of msgs) {
    const msg = m as any;
    if (!msg || typeof msg !== "object") continue;
    const parts = Array.isArray(msg.content) ? msg.content : Array.isArray(msg.parts) ? msg.parts : undefined;
    if (!Array.isArray(parts)) continue;
    for (const p of parts) {
      const part = p as any;
      if (part?.type !== "tool" || part?.state?.status !== "error") continue;
      out.push({
        name: typeof part.name === "string" ? part.name : "tool",
        error: typeof part.state.error === "string" ? part.state.error : "",
      });
    }
  }
  return out;
}

export default Plugin.define({
  id: "tiberius-memory",
  async setup(ctx) {
    const opts = (ctx.options ?? {}) as Options;
    const engine = opts.engine ?? ["python3", "-m", "tiberius.cli"];
    const baseArgs = opts.db ? ["--db", opts.db] : [];
    // Per-turn (query-conditioned) injection is the default — matching the
    // Hermes provider's per-turn prefetch(), where recall tracks the question
    // rather than a session-start snapshot. injectPerTurn: false reverts to
    // the one-shot session-start push.
    const injectPerTurn = opts.injectPerTurn ?? true;
    // Skill catalog (docs/skill-retrieval.md §3): everything skill-related is
    // gated on skillDirs — unset means zero behavior change (no engine calls,
    // no system-prompt blocks, no tools).
    const skillDirs = Array.isArray(opts.skillDirs) ? opts.skillDirs.map(String).filter(Boolean) : [];
    const skillsEnabled = skillDirs.length > 0;
    const skillsTop = Math.max(1, opts.skillsTop ?? 3);
    const skillsFloor = Math.max(1, opts.skillsFloor ?? 2);
    const injected = new Set<string>();
    // User-message ids already fed to extract, per session: each turn sends only
    // the delta, so extract cost stays O(new messages) instead of O(session).
    // A hot-reload loses this map and re-extracts a session's history once —
    // idempotent under UNIQUE(content).
    const extractedUserMsgs = new Map<string, Set<string>>();
    // Per-turn injection state (only used when per-turn injection is on): the last user
    // message text searched per session (model calls within the same turn
    // re-dispatch the same messages — no engine call needed) and the
    // fact_ids already injected per session (each turn injects only what is
    // new to that turn).
    const lastSearched = new Map<string, string>();
    const injectedFacts = new Map<string, Set<number>>();
    // Skill-injection state (skillDirs only): sessions that already ran
    // skill-sync at session start, the skill fact_ids already shown per
    // session (floor + per-turn blocks share it — a skill shown in the floor
    // is not re-pushed by the per-turn search), and the last user message
    // text skill-searched per session (same per-turn dedupe as facts).
    const syncedSessions = new Set<string>();
    const injectedSkills = new Map<string, Set<number>>();
    const lastSkillSearch = new Map<string, string>();
    // Skill usage feedback (session end): skills that already got
    // `feedback helpful` per session — the handler fires once per COMPLETED
    // TURN with the full transcript, so re-loads from earlier turns must not
    // re-train trust. (Hot-reload loses this map and can re-send a session's
    // feedback once — bounded, and trust is clamped to [0, 1].)
    const skillFeedbackSent = new Map<string, Set<string>>();
    // Dream marks (docs/dreaming.md): the mark store path — the option
    // (a $HERMES_HOME placeholder expands from the environment, the
    // provider's own path convention); unset = no marks (the feature is
    // inert, like skillDirs). The engine owns the queue: a dedicated
    // SQLite file (0600, schema-validated), never the memory store, never
    // loose files on disk.
    const dreamDb =
      typeof opts.dreamDb === "string" && opts.dreamDb
        ? process.env.HERMES_HOME
          ? opts.dreamDb.replace(/\$\{?HERMES_HOME\}?/g, process.env.HERMES_HOME)
          : opts.dreamDb
        : undefined;
    // The dream path rides the child's env (TIBERIUS_DREAM_DB — the resolution
    // resolve_dream_db_path already honors), never a subcommand-level flag:
    // --dream-db is a MAIN-parser option, and argparse refuses it after the
    // verb (the flag-form call exits 2 with usage — which the mark's error
    // path swallowed: the dream marks were silently never recorded). env stays
    // undefined when there is nothing to override, so the children otherwise
    // inherit the container's baked-in env untouched.
    const envOverride: Record<string, string> = {};
    if (opts.pythonpath) envOverride.PYTHONPATH = opts.pythonpath; // else: container's baked-in ENV PYTHONPATH
    if (dreamDb) envOverride.TIBERIUS_DREAM_DB = dreamDb;
    const env = Object.keys(envOverride).length > 0 ? envOverride : undefined;
    // Event types already marked per session — one mark per event type per
    // session (the skillFeedbackSent pattern; hot-reload can re-mark once,
    // bounded: the queue's UNIQUE(source, session, event, turn) key makes a
    // re-mark after a lost map an idempotent upsert).
    const dreamMarked = new Map<string, Set<string>>();
    // Message ids already seen per session: the handler re-fetches the FULL
    // transcript every turn, so "in the turn" (the spec's trigger scope) is
    // the delta against what the previous pass saw (the extract-delta
    // pattern). On a session's first pass (fresh plugin / hot reload) the
    // whole history counts as the turn — bounded by the per-event dedupe.
    const dreamSeenMsgs = new Map<string, Set<string>>();
    // Directory handoff (docs/handoff.md): sessions whose handoff block was
    // already surfaced (one load per session — the first dispatch), and
    // sessions that set a checkpoint through the tool since the last
    // promotion — the completed-turn loop promotes those to the directory's
    // handoff. OpenCode has no session-shutdown hook, so the completed-turn
    // event is the closest surface; a hot reload loses both maps (a pending
    // promotion is retried when the session next sets a checkpoint, and the
    // block re-surfaces once per fresh plugin — bounded, and the store is
    // the source of truth either way).
    const handoffShown = new Set<string>();
    const checkpointDirty = new Set<string>();
    // Project facet on writes (docs/project-facet.md): the session's project,
    // resolved from the session record's directory (the same resolution the
    // handoff scope uses — the session's cwd, NOT the server process cwd) and
    // cached per session. Unresolvable (no session record, no directory): the
    // write carries no facet, exactly like a bare CLI add without --project.
    const projectBySession = new Map<string, string | undefined>();
    const projectFor = async (sessionID?: string): Promise<string | undefined> => {
      if (!sessionID) return undefined;
      if (projectBySession.has(sessionID)) return projectBySession.get(sessionID);
      let dir = "";
      try {
        const sess = await ctx.session.get({ sessionID });
        dir = (sess as any)?.location?.directory ?? "";
      } catch { /* no session record: the write carries no facet */ }
      const project = dir ? await resolveProject(dir) : undefined;
      projectBySession.set(sessionID, project);
      return project;
    };

    // --- tools ---------------------------------------------------------------
    ctx.tool.transform((e) => {
      e.add({
        name: "memory_search",
        description: "Search long-term local memory (facts about the user, the environment, projects, decisions, preferences). Call it before answering anything about the environment, the project, or user preferences, and before starting work a past decision may affect. Conversation context is not a substitute — stored facts may not be in it. The response carries a one-line \"note\" when there is a follow-up to act on (hits) or a retry suggestion (no matches) — act on it at the moment of the response.",
        input: { type: "object", properties: { query: { type: "string", description: "Keywords for the fact you need" }, top: { type: "integer", description: "Max results (default 5)" }, since: { type: "string", description: "Only facts created at or after: ISO date (UTC) or relative (30m/2h/7d/2w)" }, categories: { type: "array", items: { type: "string" }, description: "Category IN list (takes precedence over a single category), e.g. [\"user_pref\", \"project\"]" }, exclude_category: { type: "string", description: "One category to drop from results (e.g. 'skill')" } }, required: ["query"] },
        execute: async (input: any) => {
          const sinceArgs = input.since ? ["--since", String(input.since)] : [];
          const catArgs = Array.isArray(input.categories) && input.categories.length ? ["--categories", ...input.categories.map(String)] : [];
          const exArgs = input.exclude_category ? ["--exclude-category", String(input.exclude_category)] : [];
          const r = await callEngine(engine, baseArgs, ["search", String(input.query), ...catArgs, ...exArgs, ...sinceArgs, "--top", String(input.top ?? 5)], undefined, env);
          const rows = (r?.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category, trust: f.trust_score }));
          // supplemental pass-through: the engine's one-line follow-up/retry note rides when
          // present, omitted when empty (the ARCHITECTURE.md supplemental-output pattern)
          return { content: JSON.stringify(r?.note ? { results: rows, note: r.note } : rows) };
        },
      });
      e.add({
        name: "memory_brief",
        description: "Token-budgeted context pack for a task: search plus entity probe in one call, relevance-floored, whole facts only, within the budget — with the store's window marker (how many more matches exist). Use it when starting a task or briefing a fresh context (e.g. a subagent prompt) instead of several separate recall calls.",
        input: { type: "object", properties: { query: { type: "string", description: "The task or topic the context is for" }, budget: { type: "integer", description: "Token budget for the block (default 300)" }, since: { type: "string", description: "Only facts created at or after: ISO date (UTC) or relative (30m/2h/7d/2w)" }, categories: { type: "array", items: { type: "string" }, description: "Category IN list for the search pool, e.g. [\"user_pref\", \"project\"]" }, exclude_category: { type: "string", description: "One category to drop from the search pool (e.g. 'skill')" } }, required: ["query"] },
        execute: async (input: any, context: any) => {
          const sinceArgs = input.since ? ["--since", String(input.since)] : [];
          const catArgs = Array.isArray(input.categories) && input.categories.length ? ["--categories", ...input.categories.map(String)] : [];
          const exArgs = input.exclude_category ? ["--exclude-category", String(input.exclude_category)] : [];
          const r: EngineResult = (await callEngine(engine, baseArgs, ["brief", String(input.query), ...catArgs, ...exArgs, ...sinceArgs, "--budget", String(input.budget ?? 300)], undefined, env)) ?? {};
          if (r.error) return { content: JSON.stringify(r) };
          // A brief IS a recall, and its output is in the conversation: mark the
          // shown facts as already-shown for this session so the per-turn
          // injector (and the per-turn skill block) do not re-surface them.
          // context is absent outside a live session (e.g. unit tests) — skip.
          const sessionID: string | undefined = context?.sessionID;
          if (typeof sessionID === "string") {
            const facts = (r.facts ?? []) as { fact_id: number }[];
            const skills = (r.skills ?? []) as { fact_id: number }[];
            let shown = injectedFacts.get(sessionID);
            if (!shown) {
              shown = new Set<number>();
              injectedFacts.set(sessionID, shown);
            }
            for (const f of facts) shown.add(f.fact_id);
            let shownSkills = injectedSkills.get(sessionID);
            if (!shownSkills) {
              shownSkills = new Set<number>();
              injectedSkills.set(sessionID, shownSkills);
            }
            for (const s of skills) shownSkills.add(s.fact_id);
          }
          return { content: renderBrief(r, String(input.query)) };
        },
      });
      e.add({
        name: "memory_drift",
        description: "Two-sided plan/state pack for a project: its plan facts (purpose, invariants — the claims it set out to hold) against the state facts accumulated since the anchor, with per-claim echo markers. Use it when the question is 'is this project drifting from what it set out to do?' — read both sides and judge; the markers are hints, not verdicts. When the 'unbacked' line is present, those plan claims have no state echo in the window since the anchor: stale, unbuilt, or never recorded — verify before treating it as drift.",
        input: {
          type: "object",
          properties: {
            project: { type: "string", description: "Project name (its plan facts are the 'plan'-tagged facts that name it)" },
            since: { type: "string", description: "State window start: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w); default: the oldest plan fact ('since the plan was declared')" },
            budget: { type: "integer", description: "Token budget for the block (default 300)" },
            top: { type: "integer", description: "Candidate pool size per state-side recall (default 20)" },
            support: { type: "number", description: "Min overlap coefficient for a state fact to count as an echo (default 0.15)" },
          },
          required: ["project"],
        },
        execute: async (input: any, context: any) => {
          const args = ["drift", String(input.project)];
          if (input.since) args.push("--since", String(input.since));
          args.push("--budget", String(input.budget ?? 300));
          if (input.top) args.push("--top", String(input.top));
          if (typeof input.support === "number") args.push("--support", String(input.support));
          const r: EngineResult = (await callEngine(engine, baseArgs, args, undefined, env)) ?? {};
          if (r.error) return { content: JSON.stringify(r) };
          // A drift IS a recall (three underlying ones), and its output is in
          // the conversation: mark the shown facts as already-shown for this
          // session so the per-turn injector does not re-surface them. context
          // is absent outside a live session (e.g. unit tests) — skip.
          const sessionID: string | undefined = context?.sessionID;
          if (typeof sessionID === "string") {
            let shown = injectedFacts.get(sessionID);
            if (!shown) {
              shown = new Set<number>();
              injectedFacts.set(sessionID, shown);
            }
            for (const f of ((r.plan as { facts?: { fact_id: number }[] })?.facts ?? [])) shown.add(f.fact_id);
            for (const f of ((r.state as { facts?: { fact_id: number }[] })?.facts ?? [])) shown.add(f.fact_id);
          }
          return { content: renderDrift(r, String(input.project)) };
        },
      });
      e.add({
        name: "memory_probe",
        description: "Recall ALL stored facts linked to an entity (a person, service, or project name). Pass entities (a list) for the union — facts linked to any of them.",
        input: { type: "object", properties: {
          entity: { type: "string", description: "One entity name" },
          entities: { type: "array", items: { type: "string" }, description: "Several entity names: union — facts linked to any of them (takes precedence over entity)" },
        } },
        execute: async (input: any) => {
          const names: string[] = (Array.isArray(input.entities) ? input.entities.map(String) : input.entity ? [String(input.entity)] : []).filter((n: string) => n);
          if (!names.length) return { content: JSON.stringify({ error: "entity or entities required" }) };
          const r = await callEngine(engine, baseArgs, ["probe", ...names], undefined, env);
          return { content: JSON.stringify((r?.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category }))) };
        },
      });
      e.add({
        name: "memory_show",
        description: "Read one stored fact by id: full content, entities, trust, and counts. Use before memory_update or memory_remove.",
        input: { type: "object", properties: { fact_id: { type: "integer", description: "The id returned by a recall tool" } }, required: ["fact_id"] },
        execute: async (input: any, context: any) => {
          const r: EngineResult = (await callEngine(engine, baseArgs, ["show", String(input.fact_id)], undefined, env)) ?? {};
          const out = r.fact ?? { error: r.error ?? `fact_id ${input.fact_id} not found` };
          // Not a recall (the engine does not count it), but the full fact
          // content lands in the conversation: mark the shown fact as
          // already-shown for this session so the per-turn injector does not
          // re-surface it. context is absent outside a live session (e.g.
          // unit tests) — skip.
          const sessionID: string | undefined = context?.sessionID;
          if (typeof sessionID === "string" && r.fact) {
            let shown = injectedFacts.get(sessionID);
            if (!shown) {
              shown = new Set<number>();
              injectedFacts.set(sessionID, shown);
            }
            shown.add(input.fact_id);
          }
          return { content: JSON.stringify(out) };
        },
      });
      e.add({
        name: "memory_related",
        description: "One hop out: facts that share entities with the given entity (what is connected to it).",
        input: { type: "object", properties: { entity: { type: "string" } }, required: ["entity"] },
        execute: async (input: any) => {
          const r = await callEngine(engine, baseArgs, ["related", String(input.entity)], undefined, env);
          return { content: JSON.stringify((r?.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category }))) };
        },
      });
      e.add({
        name: "memory_reason",
        description: "Compositional recall: facts linked to ALL of the given entities. Use for questions that span two or more.",
        input: { type: "object", properties: { entities: { type: "array", items: { type: "string" }, description: "Entity names the fact must relate to all of" }, top: { type: "integer", description: "Max results (default 5)" } }, required: ["entities"] },
        execute: async (input: any) => {
          const ents = (input.entities as string[]).map(String);
          const r = await callEngine(engine, baseArgs, ["reason", ...ents, "--top", String(input.top ?? 5)], undefined, env);
          return { content: JSON.stringify((r?.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category, trust: f.trust_score }))) };
        },
      });
      e.add({
        name: "memory_feedback",
        description: "Rate a recalled fact after using it: helpful if it was accurate, unhelpful if outdated. Trains trust scores — call this after acting on a fact. Pass fact_ids (list) to rate several in one call; each bad id is reported, not raised.",
        input: { type: "object", properties: { fact_id: { type: "integer", description: "The id returned by a recall tool" }, fact_ids: { type: "array", items: { type: "integer" }, description: "Fact ids to rate in one call (same rating). Mutually exclusive with fact_id." }, rating: { type: "string", enum: ["helpful", "unhelpful"] } }, required: ["rating"] },
        execute: async (input: any) => {
          const hasSingle = input.fact_id != null;
          const hasBatch = Array.isArray(input.fact_ids) && input.fact_ids.length;
          if (hasSingle && hasBatch) return { content: JSON.stringify({ error: "provide fact_id OR fact_ids, not both" }) };
          if (!hasSingle && !hasBatch) return { content: JSON.stringify({ error: "provide fact_id or a non-empty fact_ids list" }) };
          const id = hasBatch ? input.fact_ids.map((n: any) => String(n)).join(",") : String(input.fact_id);
          const r = await callEngine(engine, baseArgs, ["feedback", id, String(input.rating)], undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_add",
        description: "Store one durable fact (a preference, decision, or project fact the user would expect to have you remember). One statement, present tense, no fluff.",
        input: { type: "object", properties: { content: { type: "string" }, category: { type: "string", description: "user_pref | project | general (default general)" }, tags: { type: "string" } }, required: ["content"] },
        execute: async (input: any, context: any) => {
          const args = ["add", String(input.content)];
          if (input.category) args.push("--category", String(input.category));
          if (input.tags) args.push("--tags", String(input.tags));
          args.push("--origin", "opencode");
          // Project facet (docs/project-facet.md): stamped from the session's
          // directory — write-time only, never inferred at read time.
          const project = await projectFor(context?.sessionID);
          if (project) args.push("--project", project);
          const r = await callEngine(engine, baseArgs, args, undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_add_batch",
        description: "Store several durable facts in one call (a session summary, a set of findings). One statement per item, present tense, no fluff. Returns {added, duplicates, fact_ids}.",
        input: { type: "object", properties: { facts: { type: "array", items: { type: "string" }, description: "Facts to store in one call (one statement each)" } }, required: ["facts"] },
        execute: async (input: any, context: any) => {
          const facts = Array.isArray(input.facts) ? input.facts : [];
          if (!facts.length) return { content: JSON.stringify({ error: "facts must be a non-empty array" }) };
          const args = ["add-batch", "--origin", "opencode"];
          // Project facet (docs/project-facet.md): stamped from the session's
          // directory — write-time only, never inferred at read time.
          const project = await projectFor(context?.sessionID);
          if (project) args.push("--project", project);
          const r = await callEngine(engine, baseArgs, args, JSON.stringify(facts), env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_update",
        description: "Update an existing fact in place: new content, tags, category, and/or a trust nudge. Prefer this over remove+add — it keeps the fact_id, entity links, and retrieval history.",
        input: { type: "object", properties: { fact_id: { type: "integer", description: "The id of the fact to update" }, content: { type: "string", description: "New full content (one statement, present tense)" }, tags: { type: "string", description: "Comma-separated tags (replaces the current tags)" }, category: { type: "string", description: "user_pref | project | tool | general" }, trust_delta: { type: "number", description: "Trust adjustment, e.g. 0.1 (clamped to 0..1)" } }, required: ["fact_id"] },
        execute: async (input: any) => {
          const args = ["update", String(input.fact_id)];
          if (input.content) args.push("--content", String(input.content));
          if (input.tags) args.push("--tags", String(input.tags));
          if (input.category) args.push("--category", String(input.category));
          if (typeof input.trust_delta === "number") args.push("--trust-delta", String(input.trust_delta));
          if (args.length === 2) return { content: JSON.stringify({ error: "nothing to update: pass content, tags, category, or trust_delta" }) };
          const r = await callEngine(engine, baseArgs, args, undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_remove",
        description: "Delete a fact by id — for facts that are wrong or obsolete. Prefer memory_update when only the content is outdated.",
        input: { type: "object", properties: { fact_id: { type: "integer", description: "The id to delete" } }, required: ["fact_id"] },
        execute: async (input: any) => {
          const r = await callEngine(engine, baseArgs, ["remove", String(input.fact_id)], undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_entities",
        description: "List entities with their linked-fact count and aliases — entity discovery for memory_probe / memory_related / memory_reason / memory_brief / memory_drift (they take an entity name; this lists the names). fact_count 0 is legal (orphaned entity).",
        input: { type: "object", properties: { top: { type: "integer", description: "Max entities (default 20)" } } },
        execute: async (input: any) => {
          // Output contract (docs/entities.md): a bare JSON array, one object per
          // entity — the engine's stdout is already the array, so pass it through.
          const r = await callEngine(engine, baseArgs, ["entities", "--top", String(input.top ?? 20)], undefined, env);
          return { content: JSON.stringify(r ?? []) };
        },
      });
      e.add({
        name: "memory_list",
        description: "Browse stored facts (find fact_ids to update or remove). Default order: trust, descending.",
        input: { type: "object", properties: { category: { type: "string", description: "user_pref | project | tool | general" }, since: { type: "string", description: "Only facts created at or after — ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)" }, top: { type: "integer", description: "Max results (default 50)" }, order: { type: "string", description: "One of: trust (default) | retrieval (most-recalled first) | recent (newest first) | stale (oldest-updated first)" } } },
        execute: async (input: any) => {
          const args = ["list"];
          if (input.category) args.push("--category", String(input.category));
          if (input.since) args.push("--since", String(input.since));
          if (input.order) args.push("--order", String(input.order));
          args.push("--top", String(input.top ?? 50));
          const r = await callEngine(engine, baseArgs, args, undefined, env);
          return { content: JSON.stringify((r?.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category, trust: f.trust_score }))) }
        },
      });
      e.add({
        name: "memory_stats",
        description: "Store orientation: total facts, entity count, category mix, trust buckets, and the stale hygiene count (low trust, old). Call once at session start or before a hygiene sweep (memory_contradict, bulk memory_remove). No input.",
        input: { type: "object", properties: {} },
        execute: async (_input: any) => {
          // Output contract (docs/stats.md): the aggregate object — pass the engine's stdout through.
          const r = await callEngine(engine, baseArgs, ["stats"], undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_checkpoint",
        description: "Session handoff: one active checkpoint per session (task/decisions/next as short lines). op 'set' (default) replaces the session's checkpoint with 'facts' (1-8 lines); 'show' reads it; 'clear' deletes it. Set it at compaction or before ending a long task; the next session shows it instead of re-deriving state from prose (docs/checkpoint.md). A checkpoint set here is promoted to the directory's handoff when the turn completes (docs/handoff.md).",
        input: { type: "object", properties: { op: { type: "string", description: "set (default) | show | clear" }, session: { type: "string", description: "Session id the checkpoint belongs to" }, facts: { type: "array", items: { type: "string" }, description: "Checkpoint lines for op 'set' (1-8, one line each)" } }, required: ["session"] },
        execute: async (input: any, context: any) => {
          const op = input.op ?? "set";
          const args = ["checkpoint", op, String(input.session)];
          if (op === "set" && Array.isArray(input.facts)) args.push(...input.facts.map(String));
          const r = await callEngine(engine, baseArgs, args, undefined, env);
          // Mark AFTER a successful set (docs/handoff.md): the completed-turn
          // loop promotes this session's checkpoint to the directory's
          // handoff. The flag is keyed on the tool's session context — the
          // session the tool ran in; the promote looks for the checkpoint
          // rows under the same session id the model passed here, so a
          // checkpoint written under a foreign id is not this session's to
          // promote (the promote is a no-op for it).
          if (op === "set" && !r?.error && context?.sessionID) checkpointDirty.add(context.sessionID);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_handoff",
        description: "Directory handoff: one active handoff per working directory (1-8 short lines) — the cross-session sibling of memory_checkpoint. op 'set' (default) replaces the directory's handoff with 'facts'; 'show' reads it; 'clear' deletes. scope defaults to the session's working directory. Write it before ending a session so the next session in the same directory starts oriented without the old session id (docs/handoff.md).",
        input: { type: "object", properties: { op: { type: "string", description: "set (default) | show | clear" }, facts: { type: "array", items: { type: "string" }, description: "Handoff lines for op 'set' (1-8, one line each)" }, scope: { type: "string", description: "Directory the handoff belongs to (default: the session's working directory)" } } },
        execute: async (input: any, context: any) => {
          const op = input.op ?? "set";
          const args = ["handoff", op];
          if (op === "set" && Array.isArray(input.facts)) args.push(...input.facts.map(String));
          // Scope defaults to the session's working directory (docs/handoff.md):
          // resolved from the session record, NOT the server process cwd (the
          // two differ whenever a session runs in a subdirectory).
          let scope = typeof input.scope === "string" && input.scope ? input.scope : "";
          if (!scope && context?.sessionID) {
            try {
              const sess = await ctx.session.get({ sessionID: context.sessionID });
              scope = (sess as any)?.location?.directory ?? "";
            } catch { /* no directory: the CLI's own cwd default applies */ }
          }
          if (scope) args.push("--scope", scope);
          const r = await callEngine(engine, baseArgs, args, undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_supersede",
        description: "Replace a stale fact: inserts a replacement and hides the old one from recall (it stays readable via memory_show, with superseded_by/superseded_at). The old fact's entities are not inherited — put them in the new content if they matter (docs/supersede.md).",
        input: { type: "object", properties: { fact_id: { type: "integer", description: "The id of the fact to supersede" }, content: { type: "string", description: "Replacement statement (one fact, present tense; must differ from every existing fact)" }, tags: { type: "string", description: "Comma-separated tags for the replacement" }, category: { type: "string", description: "user_pref | project | tool | general" } }, required: ["fact_id", "content"] },
        execute: async (input: any) => {
          const args = ["supersede", String(input.fact_id), String(input.content)];
          if (input.tags) args.push("--tags", String(input.tags));
          if (input.category) args.push("--category", String(input.category));
          args.push("--origin", "opencode");
          const r = await callEngine(engine, baseArgs, args, undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      e.add({
        name: "memory_merge",
        description: "Fold one fact into another (near-duplicate resolution): 'from' is deleted, its content concatenated onto 'into', trust = max, entities/tags = union — atomic, so no entity link is silently dropped (the hazard of update+remove). The 'into' fact_id survives (docs/merge.md). Use memory_update afterwards if you want a rewritten single statement.",
        input: { type: "object", properties: { from_fact_id: { type: "integer", description: "The fact to fold away (deleted; its content/entities/tags move onto 'into')" }, into_fact_id: { type: "integer", description: "The surviving fact (its fact_id is returned with the merged row)" } }, required: ["from_fact_id", "into_fact_id"] },
        execute: async (input: any) => {
          const r = await callEngine(engine, baseArgs, ["merge", String(input.from_fact_id), String(input.into_fact_id)], undefined, env);
          return { content: JSON.stringify(r ?? {}) };
        },
      });
      if (skillsEnabled) {
        // Skill-catalog tools (skillDirs set): the escape hatch past the
        // per-turn top-k, and the body loader for skills the built-in skill
        // tool does not index (it rejects unindexed ids — verified 2026-10-27).
        e.add({
          name: "memory_skill_search",
          description: "Search the skill catalog (task-specific instruction documents) by keyword, for skills not in the injected skill block. Returns skill ids — load one with the skill tool (if indexed) or memory_skill_load.",
          input: { type: "object", properties: { query: { type: "string", description: "Keywords for the relevant skill should match" }, top: { type: "integer", description: "Max results (default 5)" } }, required: ["query"] },
          execute: async (input: any) => {
            const r = await callEngine(engine, baseArgs, ["search", String(input.query), "--category", "skill", "--top", String(input.top ?? 5)], undefined, env);
            return { content: JSON.stringify((r?.results ?? []).map((f) => ({ id: skillIdOf(f), fact_id: f.fact_id, description: skillDescription(f.content) }))) };
          },
        });
        e.add({
          name: "memory_skill_load",
          description: "Load the full SKILL.md body of a catalog skill by its id (from the injected skill block or memory_skill_search). Use it for skills the built-in skill tool does not index.",
          input: { type: "object", properties: { name: { type: "string", description: "Skill id" } }, required: ["name"] },
          execute: async (input: any) => {
            const name = String(input.name);
            // Skill catalogs are small: one list call resolves the skill-dir
            // tag (the store has no by-tag lookup — list is the public surface).
            const r = await callEngine(engine, baseArgs, ["list", "--category", "skill", "--top", "1000"], undefined, env);
            const f = (r?.results ?? []).find((x) => skillIdOf(x) === name);
            if (!f) return { content: JSON.stringify({ error: `skill ${name} not found in the catalog` }) };
            const dir = skillDirOf(f);
            if (!dir) return { content: JSON.stringify({ error: `skill ${name} has no skill-dir tag (was it added by skill-sync?)` }) };
            const file = join(dir, "SKILL.md");
            try {
              const body = readFileSync(file, "utf8");
              return { content: body.length > SKILL_BODY_MAX ? body.slice(0, SKILL_BODY_MAX) + "\n[truncated]" : body };
            } catch (e) {
              return { content: JSON.stringify({ error: `cannot read ${file}: ${e instanceof Error ? e.message : String(e)}` }) };
            }
          },
        });
      }
    });

    // --- context injection: per-turn by default (query-conditioned) ----------
    // Verified against live OpenCode 2.0.28 (2026-10): event.messages carries
    // provider-shaped messages ({ role, content: [{ type: "text", text }] }),
    // and event.system is snapshotted when the hook's promise settles — the
    // search must be AWAITED, a fire-and-forget .then() lands after dispatch.
    // Cost: ~one engine start (100-300ms locally) on the first model call per
    // session. Errors stay swallowed: memory must never break model dispatch.
    ctx.session.hook("context", async (event) => {
      // The LAST user message. event.messages is chronological and
      // provider-shaped ({ role, content: [...] }); a compacted session leads
      // with its summary block AS a user message, so .reverse() would pick the
      // summary instead of the current question (latent in the original
      // one-shot code, where first == last on a session's first dispatch).
      const lastUser = [...event.messages]
        .filter((m: any) => (m?.role ?? m?.type) === "user")
        .map(messageText)
        .filter(Boolean)
        .pop();
      if (!lastUser) return;
      const query = lastUser.slice(0, 200);
      // Directory handoff (docs/handoff.md): the FIRST dispatch per session
      // loads the session directory's active handoff — the previous session's
      // structured state — and pushes it into the system prompt without
      // being asked. One engine call + one session lookup per session;
      // outage discipline as elsewhere: mark before the calls (a down engine
      // skips the rest of the session rather than re-delaying every model
      // call), swallow everything. The block leads the system prompt:
      // orientation before recall.
      if (!handoffShown.has(event.sessionID)) {
        handoffShown.add(event.sessionID);
        try {
          let directory = "";
          try {
            const sess = await ctx.session.get({ sessionID: event.sessionID });
            directory = (sess as any)?.location?.directory ?? "";
          } catch { /* no directory: the CLI's own cwd default applies */ }
          const hoArgs = ["handoff", "show"];
          if (directory) hoArgs.push("--scope", directory);
          const r = await runEngine(engine, baseArgs, hoArgs, undefined, env);
          const rows = (r?.results ?? []) as { content: string; age_days?: number; stale?: boolean }[];
          if (rows.length) {
            event.system.push({ type: "text", text: renderHandoffBlock(rows) });
          }
        } catch { /* memory must never break model dispatch */ }
      }
      if (skillsEnabled) {
        // Skill catalog (docs/skill-retrieval.md §3). Same outage discipline
        // as the facts path: mark the session before the engine call (a down
        // engine skips the rest of the session rather than re-delaying every
        // model call), and swallow everything — memory must never break
        // dispatch.
        if (!syncedSessions.has(event.sessionID)) {
          syncedSessions.add(event.sessionID);
          try {
            await runEngine(engine, baseArgs, skillSyncArgs(skillDirs), undefined, env);
          } catch { /* best-effort: no catalog this session rather than a stuck dispatch */ }
          let seen = injectedSkills.get(event.sessionID);
          if (!seen) {
            seen = new Set<number>();
            injectedSkills.set(event.sessionID, seen);
          }
          // Session-start trust floor: proven workhorses stay visible every
          // session (top-N by trust — list orders by trust_score DESC).
          try {
            const r = await runEngine(engine, baseArgs, ["list", "--category", "skill", "--top", String(skillsFloor)], undefined, env);
            const fresh = freshInjectionFacts(r?.results ?? [], seen, skillsFloor);
            for (const f of fresh) seen.add(f.fact_id);
            if (fresh.length) {
              event.system.push({
                type: "text",
                text: renderSkillBlock(fresh, "Skills available this session (load with the skill tool if indexed, or memory_skill_load otherwise):"),
              });
            }
          } catch { /* memory must never break model dispatch */ }
        }
        // Per-turn ranked search, beside the facts search: the skills relevant
        // to THIS turn. The lastSkillSearch dedupe mirrors lastSearched — model
        // calls within the same turn re-dispatch the same message and cost
        // nothing. injectPerTurn: false keeps the session-start floor only.
        if (injectPerTurn && lastSkillSearch.get(event.sessionID) !== query) {
          lastSkillSearch.set(event.sessionID, query);
          let seen = injectedSkills.get(event.sessionID);
          if (!seen) {
            seen = new Set<number>();
            injectedSkills.set(event.sessionID, seen);
          }
          try {
            const r = await runEngine(engine, baseArgs, ["search", query, "--category", "skill", "--top", String(skillsTop)], undefined, env);
            const fresh = freshInjectionFacts(r?.results ?? [], seen, skillsTop);
            for (const f of fresh) seen.add(f.fact_id);
            if (fresh.length) {
              event.system.push({
                type: "text",
                text: renderSkillBlock(fresh, "Skills relevant to this turn (load with the skill tool if indexed, or memory_skill_load otherwise):"),
              });
            }
          } catch { /* memory must never break model dispatch */ }
        }
      }
      if (injectPerTurn) {
        // Per-turn: every new user message gets its own search; facts already
        // shown this session are not re-pushed (each turn injects only what is
        // new to that turn). Later model calls within the same turn re-dispatch
        // the same last user message — the lastSearched check skips them, so
        // the cost is one engine start per turn, not per model call.
        if (lastSearched.get(event.sessionID) === query) return;
        // Mark BEFORE the search: if the engine is down, we skip rather than
        // re-delaying dispatch on every later model call this turn.
        lastSearched.set(event.sessionID, query);
        let seen = injectedFacts.get(event.sessionID);
        if (!seen) {
          seen = new Set<number>();
          injectedFacts.set(event.sessionID, seen);
        }
        try {
          const r = await runEngine(engine, baseArgs, ["search", query, "--top", "10"], undefined, env);
          const fresh = freshInjectionFacts(r?.results ?? [], seen, 3);
          for (const f of fresh) seen.add(f.fact_id);
          if (fresh.length) {
            const more = typeof r?.total === "number" && r.total > fresh.length ? ` (store has ${r.total} matches)` : "";
            event.system.push({ type: "text", text: `Relevant stored memory${more} (search with the memory_search tool for more):\n${fresh.map((f) => `- [${f.fact_id}] ${f.content}${ageMarker(f)}`).join("\n")}` });
          }
        } catch { /* memory must never break model dispatch */ }
        return;
      }
      if (injected.has(event.sessionID)) return;
      // Mark injected BEFORE the search: if the engine is down, we skip
      // rather than retrying (and re-delaying) dispatch on every later model
      // call this session. The trade is one missed injection per outage.
      injected.add(event.sessionID);
      try {
        const r = await runEngine(engine, baseArgs, ["search", query, "--top", String(opts.injectTop ?? 4)], undefined, env);
        const facts = (r?.results ?? []).map((f) => `- [${f.fact_id}] ${f.content}${ageMarker(f)}`);
        if (facts.length) {
          const more = typeof r?.total === "number" && r.total > facts.length ? ` (store has ${r.total} matches)` : "";
          event.system.push({ type: "text", text: `Relevant stored memory${more} (search with the memory_search tool for more):\n${facts.join("\n")}` });
        }
      } catch { /* memory must never break model dispatch */ }
    });

    // --- session end: regex-extract statements from user messages ------------
    const ac = new AbortController();
    (async () => {
      const events = await ctx.event.subscribe({ signal: ac.signal });
      for await (const ev of events as AsyncIterable<any>) {
        const type: string = ev?.type ?? ev?.properties?.type ?? "";
        if (type !== "session.execution.succeeded" && type !== "session.execution.interrupted") continue;
        // Fires once per completed turn. Only messages not yet extracted are
        // sent (per-session id tracking); re-sends after a failed turn are
        // safe — add_fact dedupes on UNIQUE(content).
        // V2 events wrap the payload in `data` (verified against live
        // OpenCode 2.0.28): { id, created, type, durable, data: { sessionID } }.
        const sessionID: string | undefined = ev?.data?.sessionID ?? ev?.properties?.sessionID ?? ev?.sessionID;
        if (!sessionID) continue;
        try {
          const raw: any[] = await ctx.session.context({ sessionID });
          // 1) Statement extraction (user messages, delta only).
          const userMsgs = raw.filter((m) => m?.type === "user" && typeof m.text === "string");
          let seen = extractedUserMsgs.get(sessionID);
          if (!seen) {
            seen = new Set<string>();
            extractedUserMsgs.set(sessionID, seen);
          }
          const fresh = freshUserMsgs(userMsgs, seen);
          const msgs = fresh
            .map((m) => ({ role: "user", content: m.text as string }))
            .filter((m) => m.content.length >= 10);
          if (msgs.length) {
            // Project facet (docs/project-facet.md): extracted rows carry the
            // session's project — write-time only, never inferred at read time.
            const project = await projectFor(sessionID);
            await runEngine(engine, baseArgs, ["extract", "--origin", "opencode", ...(project ? ["--project", project] : [])], JSON.stringify(msgs), env);
            // Mark AFTER the engine call: a failed turn retries its messages next turn.
            for (const m of fresh) if (typeof m.id === "string") seen.add(m.id);
          }
          // 2) Skill usage feedback (docs/skill-retrieval.md §3): a skill that
          // was loaded gets `feedback helpful` ONCE per session — the learned-
          // ranking signal. Gated on skillDirs like the rest of the skill
          // feature: with options unset, a built-in skill load in the
          // transcript must not trigger skill-catalog engine calls or trust
          // changes (zero behavior change is the contract). The handler fires
          // once per completed turn with the full transcript, so dedupe
          // against what was already sent.
          if (skillsEnabled) {
            const loads = skillLoadNames(raw);
            if (loads.length) {
              let sent = skillFeedbackSent.get(sessionID);
              if (!sent) {
                sent = new Set<string>();
                skillFeedbackSent.set(sessionID, sent);
              }
              const freshLoads = [...new Set(loads)].filter((n) => !sent.has(n));
              if (freshLoads.length) {
                try {
                  const list = await runEngine(engine, baseArgs, ["list", "--category", "skill", "--top", "1000"], undefined, env);
                  const byId = new Map<string, number>((list?.results ?? []).map((f) => [skillIdOf(f), f.fact_id as number]));
                  for (const n of freshLoads) {
                    const fid = byId.get(n);
                    if (fid === undefined) continue; // load of an out-of-catalog skill — nothing to train
                    await runEngine(engine, baseArgs, ["feedback", String(fid), "helpful"], undefined, env);
                    // Mark only after a successful call: a failed turn retries next turn.
                    sent.add(n);
                  }
                } catch { /* best-effort */ }
              }
            }
          }
          // 3) Dream marks (docs/dreaming.md): the salient failures of the turn
          //    that just completed become one mark per event type per session
          //    in the engine's dream queue, for the offline dream pass to
          //    drain. An engine call (`dream mark`), best-effort, never
          //    breaking the turn — a failed call leaves the event unmarked so
          //    the next turn retries (the skillFeedback pattern). Gated on the
          //    dreamDb option: unset means zero behavior change, like
          //    skillDirs.
          if (dreamDb) {
            let marked = dreamMarked.get(sessionID);
            if (!marked) {
              marked = new Set<string>();
              dreamMarked.set(sessionID, marked);
            }
            let seenMsgs = dreamSeenMsgs.get(sessionID);
            if (!seenMsgs) {
              seenMsgs = new Set<string>();
              dreamSeenMsgs.set(sessionID, seenMsgs);
            }
            // "In the turn" (the spec's trigger scope): the messages new to
            // this pass — the handler re-fetches the full transcript every
            // turn, so the seen set IS the turn delta (the extract-delta
            // pattern). A message without an id is always fresh (it can't be
            // tracked); the per-event dedupe bounds any re-count.
            const turnMsgs = raw.filter((m) => {
              const id = (m as any)?.id;
              return typeof id !== "string" || !seenMsgs.has(id);
            });
            // Turn id for the queue's idempotency key: the last transcript
            // message id at mark time — stable across a hot reload, so a
            // re-mark after a lost dedupe map upserts the same row.
            const turnID = (() => {
              const last = [...raw].reverse().find((m) => typeof (m as any)?.id === "string") as any;
              return last ? last.id : `t${Date.now()}`;
            })();
            const markDream = async (event: string, summary: string, evidence: string) => {
              await runEngine(engine, baseArgs, [
                "dream", "mark",
                "--source", "opencode",
                "--session", sessionID,
                "--event", event,
                "--turn", turnID,
                "--summary", summary,
                "--evidence", evidence,
              ], undefined, env); // the dream path rides TIBERIUS_DREAM_DB in env, not a flag (see the env note)
            };
            // repeated_tool_error: >= 2 failed tool calls in the turn.
            if (!marked.has("repeated_tool_error")) {
              const failed = failedToolParts(turnMsgs);
              if (failed.length >= 2) {
                const names = [...new Set(failed.map((f) => f.name))].join(", ");
                const summary = `repeated tool errors (${failed.length} failed calls: ${names})`.replace(/\s+/g, " ").slice(0, 200);
                const evidence = failed.map((f) => `${f.name}: ${f.error}`).join("\n").slice(0, 1000);
                await markDream("repeated_tool_error", summary, evidence);
                // Mark only after a successful call: a failed call retries next turn.
                marked.add("repeated_tool_error");
              }
            }
            // user_correction: a NEW user message starting with a correction
            // cue (the fresh user msgs, already computed for the extract).
            if (!marked.has("user_correction")) {
              const corr = fresh.find((m) => correctionCue(m.text as string));
              if (corr) {
                const text = corr.text as string;
                const summary = `user correction: ${text.replace(/\s+/g, " ").trim()}`.slice(0, 200);
                await markDream("user_correction", summary, text.slice(0, 1000));
                marked.add("user_correction");
              }
            }
            // Remember every id this pass saw, so the NEXT pass's turn delta is
            // only what is new (after the checks: a message must still count
            // as this turn's while it is being assessed).
            for (const m of raw) if (typeof (m as any)?.id === "string") seenMsgs.add((m as any).id);
          }
          // 4) Handoff promotion (docs/handoff.md): a session that set a
          //    checkpoint through memory_checkpoint since the last promotion
          //    MOVES it to the directory's handoff when the turn completes.
          //    OpenCode has no session-shutdown hook, so the completed-turn
          //    event is the closest surface — and promoting as soon as the
          //    turn ends also survives a crash. The dirty flag is cleared
          //    only after a successful promote: a down engine retries on the
          //    next completed turn (the promote is idempotent — a second run
          //    finds no checkpoint rows and is a no-op that keeps the
          //    handoff). Sessions without a pending checkpoint skip the
          //    engine call entirely.
          if (checkpointDirty.has(sessionID)) {
            try {
              const sess = await ctx.session.get({ sessionID });
              const directory = (sess as any)?.location?.directory;
              if (directory) {
                const r = await runEngine(engine, baseArgs, ["handoff", "promote", sessionID, "--scope", directory], undefined, env);
                if (!(r as any)?.error) checkpointDirty.delete(sessionID);
              }
            } catch { /* best-effort: retry on the next completed turn */ }
          }
        } catch { /* best-effort */ }
      }
    })().catch(() => {});

    return () => {
      ac.abort();
      // Don't leave in-flight engines behind on hot reload / server shutdown —
      // an orphaned python process could keep the DB write-locked.
      for (const child of activeChildren) child.kill("SIGTERM");
      activeChildren.clear();
    };
  },
});
