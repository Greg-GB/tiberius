/**
 * tiberius — local memory for Pi (native extension).
 *
 * Wraps the tiberius Python engine (this repo) in a local subprocess — one
 * implementation of the memory heuristics, not a port. No network: the
 * engine runs locally against a local SQLite file (the core never runs
 * inside the pi process, and nothing crosses the network).
 *
 * Install (the repo must live on this machine):
 *   - point pi at this directory: `~/.pi/agent/extensions/tiberius/`
 *     (copy or symlink of this `pi/` dir — it carries a `pi.extensions`
 *     manifest for auto-discovery), or an `extensions` entry in
 *     `~/.pi/agent/settings.json` (`"/path/to/tiberius/pi"`).
 *   - python3 with stdlib sqlite3; `pythonpath` (option below) set to the
 *     repo parent so `python3 -m tiberius.cli` resolves (or `pip install`
 *     the repo, then it resolves without it).
 *
 * Options (`~/.tiberius/pi.json` — all keys optional; environment
 * overrides win: TIBERIUS_DB, TIBERIUS_ENGINE (JSON array),
 * TIBERIUS_PYTHONPATH, TIBERIUS_DREAM_DB):
 *   db           SQLite path (default ~/.tiberius/memory.db)
 *   engine       argv for the engine (default ["python3", "-m", "tiberius.cli"])
 *   pythonpath   PYTHONPATH for the engine (the repo parent)
 *   injectTop    facts injected on the session's first user message when
 *                injectPerTurn is false (default 4)
 *   injectPerTurn  per-run injection (default true): each new user message
 *                is searched and newly relevant facts (up to 3, deduped per
 *                session) are added to the `tiberius` system-prompt section
 *                — query-conditioned recall, matching the Hermes provider's
 *                per-turn prefetch and the OpenCode plugin's per-turn
 *                injection. false = one-shot session-start push.
 *   injectSessionCap  session-level cap on injected fact lines (default 20):
 *                the section is append-only, and this is the bound that
 *                keeps a long session from growing it without end
 *   broadExtract   settle-time extraction also harvests broad sentence-initial
 *                declaratives ("the server is at …", "we use X for Y"); they are
 *                written below the recall floor and join recall only after
 *                helpful feedback (docs/auto-extract.md). Off by default.
 *   skillDirs    directories of <skill-name>/SKILL.md subdirs (skill
 *                catalog). If set: the dirs are indexed by pi natively
 *                (resources_discover — the built-in skill index covers
 *                them), skill-sync at session start, a trust-floor +
 *                per-run ranked skill block in the memory section, two
 *                extra tools (memory_skill_search / memory_skill_load),
 *                and session-end usage feedback. Unset: zero behavior
 *                change (no skill calls, no block, no tools).
 *   skillsTop    per-run skill search top-k (default 3, when skillDirs set)
 *   skillsFloor  session-start skill block top-N by trust (default 2)
 *   dreamDb      dream mark store path (docs/dreaming.md; a $HERMES_HOME
 *                placeholder expands from the environment). If set: the
 *                settled handler records salient failures (two or more
 *                failed tool calls in the delta, a user correction) in the
 *                engine's dream queue. Unset: the feature is inert.
 *
 * What it does:
 *   - tools: memory_search / memory_brief / memory_drift / memory_probe /
 *     memory_show / memory_entities / memory_related / memory_reason /
 *     memory_add / memory_add_batch / memory_feedback / memory_update /
 *     memory_remove / memory_list / memory_stats / memory_checkpoint /
 *     memory_handoff / memory_supersede / memory_merge — the same operation
 *     surface as the Hermes provider and the OpenCode plugin
 *     (skills/tiberius-usage/SKILL.md says how to use them well)
 *   - context: before_agent_start — each new user message is searched and
 *     newly relevant facts accumulate in the `tiberius` system-prompt
 *     section (pi diffs section changes into small patch messages, so the
 *     cached prefix survives); injectPerTurn: false reverts to a one-shot
 *     push on the session's first user message
 *   - session start: the directory's active handoff (docs/handoff.md) is
 *     loaded and surfaced at the top of the section — a new session in a
 *     directory starts oriented from the previous session's structured
 *     state, without being asked; skill-sync + trust floor (skillDirs only)
 *   - session shutdown: the session's checkpoint is promoted to the
 *     directory's handoff (best-effort, before the engine children are
 *     killed), then in-flight engines are killed
 *   - agent_settled: regex-extract statements from new user messages
 *     (idempotent delta), skill usage feedback (a loaded SKILL.md earns
 *     one `feedback helpful` per session), dream marks (dreamDb only)
 *
 * Memory must never break model dispatch — every engine call is caught and
 * swallowed; the injection path uses a short timeout so a hung engine can
 * never hold the user's prompt.
 */
import { execFile, spawn, type ChildProcess } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, join } from "node:path";
import type {
  BeforeAgentStartEvent,
  ExtensionAPI,
  ExtensionContext,
} from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

export type PiOptions = {
  db?: string;
  engine?: string[];
  pythonpath?: string;
  injectTop?: number;
  injectPerTurn?: boolean;
  injectSessionCap?: number;
  broadExtract?: boolean;
  skillDirs?: string[];
  skillsTop?: number;
  skillsFloor?: number;
  dreamDb?: string;
};

type EngineResult = {
  results?: {
    fact_id: number;
    content: string;
    category?: string;
    trust_score?: number;
    tags?: string;
    created_at?: string;
    support?: { count: number; best: number } | null;
  }[];
  facts?: { fact_id: number; content: string }[];
  skills?: { fact_id: number; content: string; tags?: string }[];
  plan?: { count: number; total: number; facts: { fact_id: number; content: string; support?: { count: number; best: number } | null }[] };
  state?: { count: number; total: number; facts: { fact_id: number; content: string; created_at?: string }[] };
  total?: number;
  entity_only?: number;
  tokens?: number;
  anchor?: string;
  unbacked?: unknown[];
  note?: string;
  fact?: { fact_id: number; content: string; [k: string]: unknown };
  [k: string]: unknown;
  error?: string;
};

// --- options ---------------------------------------------------------------

const DEFAULT_CONFIG_PATH = join(homedir(), ".tiberius", "pi.json");

function asString(v: unknown): string | undefined {
  return typeof v === "string" && v ? v : undefined;
}
function asNumber(v: unknown): number | undefined {
  return typeof v === "number" && Number.isFinite(v) ? v : undefined;
}
function asStringArray(v: unknown): string[] | undefined {
  if (!Array.isArray(v)) return undefined;
  const out = v.filter((x): x is string => typeof x === "string" && x.length > 0);
  return out.length ? out : undefined;
}
function asEngine(v: unknown): string[] | undefined {
  if (!Array.isArray(v) || !v.length) return undefined;
  const out = v.filter((x): x is string => typeof x === "string" && x.length > 0);
  return out.length ? out : undefined;
}

/**
 * Resolve adapter options: `~/.tiberius/pi.json` (or `configPath` for
 * tests), with environment overrides (TIBERIUS_DB / TIBERIUS_ENGINE /
 * TIBERIUS_PYTHONPATH / TIBERIUS_DREAM_DB). A missing or malformed config
 * degrades to defaults — options can never break extension load.
 */
export function loadPiOptions(
  env: NodeJS.ProcessEnv = process.env,
  configPath: string = DEFAULT_CONFIG_PATH,
): PiOptions {
  let file: Record<string, unknown> = {};
  try {
    if (existsSync(configPath)) file = JSON.parse(readFileSync(configPath, "utf8"));
  } catch {
    file = {};
  }
  let engine = asEngine(file.engine);
  const envEngine = asString(env.TIBERIUS_ENGINE);
  if (envEngine) {
    try {
      engine = asEngine(JSON.parse(envEngine));
    } catch {
      /* malformed env engine: keep the file/default */
    }
  }
  const opts: PiOptions = {
    db: asString(env.TIBERIUS_DB) ?? asString(file.db),
    engine,
    pythonpath: asString(env.TIBERIUS_PYTHONPATH) ?? asString(file.pythonpath),
    injectTop: asNumber(file.injectTop),
    injectPerTurn: typeof file.injectPerTurn === "boolean" ? file.injectPerTurn : undefined,
    injectSessionCap: asNumber(file.injectSessionCap),
    broadExtract: typeof file.broadExtract === "boolean" ? file.broadExtract : undefined,
    skillDirs: asStringArray(file.skillDirs),
    skillsTop: asNumber(file.skillsTop),
    skillsFloor: asNumber(file.skillsFloor),
    dreamDb: asString(env.TIBERIUS_DREAM_DB) ?? asString(file.dreamDb),
  };
  // $HERMES_HOME placeholder expansion (the provider's own path convention).
  const hh = process.env.HERMES_HOME;
  if (hh) {
    const expand = (s: string | undefined) => (s ? s.replace(/\$\{?HERMES_HOME\}?/g, hh) : s);
    opts.db = expand(opts.db);
    opts.dreamDb = expand(opts.dreamDb);
    opts.skillDirs = opts.skillDirs?.map(expand).filter((s): s is string => s !== undefined);
  }
  return opts;
}

// --- engine subprocess ------------------------------------------------------

// Engine calls are local and fast (~100-300ms for the Python start). The
// timeout exists so a hung subprocess (locked DB, wedged filesystem) can
// never hang the model.
export const ENGINE_TIMEOUT_MS = 30_000;
// The injection path runs synchronously before the model dispatch: a hung
// engine must not hold the user's prompt for 30s, so it gets its own,
// shorter deadline.
export const INJECT_TIMEOUT_MS = 10_000;
// The shutdown promote (docs/handoff.md) runs before the engine children are
// killed: a hung engine must not stall the host's quit, so it gets its own,
// short deadline too.
export const PROMOTE_TIMEOUT_MS = 5_000;
// The backup sweep (docs/backup.md §Scheduled regime) copies a store that can
// be large and runs off the critical path: its own, generous deadline — a hung
// sweep is killed at this bound and simply retries on the next tick.
export const BACKUP_SWEEP_TIMEOUT_MS = 120_000;
// A store with fewer facts than this is "new": on the session's first user
// run the section carries a bootstrap note, so an empty search reads as
// "nothing stored yet" rather than "nothing relevant".
export const COLD_STORE_THRESHOLD = 10;

// Engine children in flight, so session shutdown (quit / reload / session
// replacement) can kill them instead of leaking orphaned python processes
// mid-write.
export const activeChildren = new Set<ChildProcess>();

// Kill an engine's whole process group (detached spawn made it the leader).
// Falls back to the direct child if the group is already gone.
export const killEngineTree = (child: ChildProcess): void => {
  if (child.pid === undefined) return;
  try {
    process.kill(-child.pid, "SIGTERM");
  } catch {
    try {
      child.kill("SIGTERM");
    } catch {
      /* already gone */
    }
  }
};

export function runEngine(
  engine: string[],
  baseArgs: string[],
  args: string[],
  input?: string,
  envOverride?: Record<string, string>,
  timeoutMs: number = ENGINE_TIMEOUT_MS,
): Promise<EngineResult | null> {
  return new Promise((resolveP, rejectP) => {
    const child = spawn(engine[0], [...engine.slice(1), ...baseArgs, ...args], {
      env: envOverride ? { ...process.env, ...envOverride } : process.env,
      stdio: ["pipe", "pipe", "pipe"],
      // Process-group leader: shutdown kills the whole tree, so an engine
      // that spawns grandchildren (sh -c wrappers, tool processes) cannot
      // orphan a grandchild holding the stdout pipe open.
      detached: true,
    });
    activeChildren.add(child);

    let stdout = "";
    let stderr = "";
    let settled = false;
    const finish = (fn: () => void): void => {
      if (!settled) {
        settled = true;
        fn();
      }
    };

    child.stdout?.on("data", (d: Buffer) => {
      stdout += d.toString("utf8");
      // Same 10 MiB cap as the execFile era: a runaway engine must not
      // OOM the host process.
      if (stdout.length > 10 * 1024 * 1024) {
        finish(() => {
          activeChildren.delete(child);
          killEngineTree(child);
          rejectP(new Error("engine output exceeded 10 MiB"));
        });
      }
    });
    child.stderr?.on("data", (d: Buffer) => {
      stderr += d.toString("utf8");
      if (stderr.length > 1024 * 1024) stderr = stderr.slice(-1024 * 1024); // keep the tail
    });

    const timer = setTimeout(() => {
      finish(() => {
        activeChildren.delete(child);
        killEngineTree(child);
        rejectP(new Error(`engine timed out after ${timeoutMs} ms`));
      });
    }, timeoutMs);
    timer.unref?.();

    child.on("error", (err) => {
      finish(() => {
        clearTimeout(timer);
        activeChildren.delete(child);
        rejectP(err);
      });
    });

    // `close` (stdio fully flushed), not `exit`: the output is complete
    // only when the pipes are closed.
    child.on("close", (code) => {
      finish(() => {
        clearTimeout(timer);
        activeChildren.delete(child);
        if (code !== 0) {
          // The CLI's error contract is JSON on stdout with exit 1 (e.g.
          // feedback on an unknown fact_id → {"error": "fact_id 999 not
          // found"}). When the engine reported structure, surface it
          // instead of the raw spawn/exit error.
          try {
            const reported: unknown = JSON.parse(stdout || "null");
            if (reported !== null && typeof reported === "object") {
              resolveP(reported as EngineResult);
              return;
            }
          } catch {
            /* not structured — report the spawn/exit error as-is */
          }
          rejectP(new Error(`engine failed: ${stderr.trim() || `exit code ${code}`}`));
          return;
        }
        try {
          resolveP(JSON.parse(stdout || "null"));
        } catch (e) {
          rejectP(e instanceof Error ? e : new Error(String(e)));
        }
      });
    });

    // `extract` / `add-batch` feed their payload on stdin — without writing
    // it and closing the stream the CLI blocks forever on stdin.read().
    if (input !== undefined && child.stdin) {
      child.stdin.on("error", () => {}); // EPIPE if the engine exits early
      child.stdin.write(input);
      child.stdin.end();
    }
  });
}

// Safe wrapper for tool executes and the settled handler: an engine failure
// becomes a consistent {"error": ...} result, never a thrown raw Node error.
// (Memory outages must degrade the answer, not crash the turn.)
export async function callEngine(
  engine: string[],
  baseArgs: string[],
  args: string[],
  input?: string,
  envOverride?: Record<string, string>,
  timeoutMs: number = ENGINE_TIMEOUT_MS,
): Promise<EngineResult | null> {
  try {
    return await runEngine(engine, baseArgs, args, input, envOverride, timeoutMs);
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

// --- transcript helpers (pi session-entry shapes) --------------------------
// A pi session entry: { type: "message", id, parentId, timestamp, message }
// where message is an AgentMessage: user (string | text/image blocks),
// assistant (text/thinking/toolCall blocks), toolResult (toolCallId,
// toolName, content, isError), system (sections, tools...).

type SessionEntry = {
  type: string;
  id?: string;
  parentId?: string | null;
  timestamp?: string;
  message?: {
    role: string;
    content: unknown;
    toolCallId?: string;
    toolName?: string;
    isError?: boolean;
  };
};

// User message text: pi user messages carry a plain string or text/image
// blocks; this joins the text blocks (images contribute nothing to a
// recall query).
export function messageText(m: unknown): string {
  const content = (m as { content?: unknown } | null)?.content;
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .filter((p): p is { type: string; text?: string } => (p as { type?: string })?.type === "text")
      .map((p) => p.text ?? "")
      .join(" ");
  }
  return "";
}

// User-message entries not yet seen (the settled handler's turn delta).
export function freshUserEntries(entries: SessionEntry[], seen: Set<string>): SessionEntry[] {
  return entries.filter(
    (e) =>
      e.type === "message" &&
      e.message?.role === "user" &&
      (typeof e.id !== "string" || !seen.has(e.id)),
  );
}

// Facts already shown to this session are not re-pushed, and at most `cap`
// new facts go in per injection (keeps the section lean).
export function freshInjectionFacts<T extends { fact_id: number }>(results: T[], seen: Set<number>, cap: number): T[] {
  return results.filter((f) => !seen.has(f.fact_id)).slice(0, cap);
}

// Failed tool calls in a set of entries (dream's repeated_tool_error signal).
export function failedToolEntries(entries: SessionEntry[]): { name: string; error: string }[] {
  const out: { name: string; error: string }[] = [];
  for (const e of entries) {
    if (e.type !== "message" || e.message?.role !== "toolResult") continue;
    if (e.message.isError !== true) continue;
    out.push({
      name: e.message.toolName ?? "tool",
      error: messageText(e.message).slice(0, 500),
    });
  }
  return out;
}

// Skill loads in a set of entries. Pi has no dedicated skill tool: a skill
// is loaded when the model reads its SKILL.md (the skill index in the
// system prompt carries the path). A load is a successful `read` call to a
// SKILL.md path — a failed read was not useful. Returns skill names
// (possibly duplicated; the caller dedupes).
export function skillLoadNames(entries: SessionEntry[]): string[] {
  const failed = new Set<string>();
  for (const e of entries) {
    if (e.type === "message" && e.message?.role === "toolResult" && e.message.isError === true) {
      if (e.message.toolCallId) failed.add(e.message.toolCallId);
    }
  }
  const names: string[] = [];
  for (const e of entries) {
    if (e.type !== "message" || e.message?.role !== "assistant") continue;
    const content = e.message.content;
    if (!Array.isArray(content)) continue;
    for (const p of content) {
      const part = p as { type?: string; id?: string; name?: string; arguments?: { path?: unknown } };
      if (part?.type !== "toolCall" || part.name !== "read") continue;
      const path = part.arguments?.path;
      if (typeof path !== "string" || basename(path) !== "SKILL.md") continue;
      if (part.id && failed.has(part.id)) continue;
      names.push(basename(dirname(path)));
    }
  }
  return names;
}

// --- skill catalog (docs/skill-retrieval.md §2) -----------------------------
// Skill facts are category-'skill' rows written by `skill-sync`: content
// '<name>: <description>', tags 'skill-id:<name>, skill-dir:<abs path>, ...'.

export const SKILL_DESC_LIMIT = 120;
export const SKILL_BODY_MAX = 32_000;

export function skillSyncArgs(dirs: string[]): string[] {
  const args = ["skill-sync"];
  for (const d of dirs) args.push("--dir", d);
  return args;
}

// The skill id from a skill fact: the skill-id tag is authoritative (it is
// what skill-sync wrote); fall back to the content prefix.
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

// memory_brief output (docs/brief.md §2): the compact block, not JSON.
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

// memory_drift output (docs/drift.md §2): the two-sided block, not JSON.
export function renderDrift(r: EngineResult, project: string): string {
  const plan = (r.plan ?? { count: 0, total: 0, facts: [] }) as NonNullable<EngineResult["plan"]>;
  const state = (r.state ?? { count: 0, total: 0, facts: [] }) as NonNullable<EngineResult["state"]>;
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

// The directory-handoff block (docs/handoff.md): the previous session's
// structured state, loaded once at session start. Age is annotation only —
// the decision was "age marker, no TTL": the reader sees how old the handoff
// is and decides whether it still applies.
export function renderHandoffLines(
  rows: { content: string; age_days?: number; stale?: boolean }[] | null,
): string[] {
  if (!Array.isArray(rows) || rows.length === 0) return [];
  const ages = rows.map((r) => (typeof r.age_days === "number" ? r.age_days : 0));
  const oldest = Math.max(...ages); // the oldest row's age IS the handoff's age
  const header = `Directory handoff from earlier work in this directory${oldest > 0 ? ` (${oldest}d old)` : ""} — verify before acting:`;
  return [header, ...rows.map((r) => `- ${r.content}${ageMarker(r)}`)];
}

// The cumulative `tiberius` system-prompt section: this session's injected
// facts and ranked skills. Append-only per session (pi diffs section
// changes into small patch messages, keeping the cached prefix); "" when
// empty, in which case no section is set. The handoff block (when present)
// leads: it is the session's orientation, not a recall.
export function renderMemorySection(
  factLines: string[],
  skillLines: string[],
  coldTotal?: number | null,
  handoffLines: string[] = [],
): string {
  const lines: string[] = [];
  if (handoffLines.length) {
    lines.push(...handoffLines);
  }
  if (typeof coldTotal === "number") {
    lines.push(
      `Store is new (${coldTotal} fact${coldTotal === 1 ? "" : "s"}): a search that returns nothing means nothing matching is stored — durable facts you learn (preferences, decisions, environment) belong in memory_add.`,
    );
  }
  if (factLines.length) {
    lines.push("Stored memory (facts relevant this session; memory_search for more, memory_probe for an entity, memory_feedback to rate what you used):");
    lines.push(...factLines);
  }
  if (skillLines.length) {
    lines.push("skills (ranked by trust; load by reading the SKILL.md in the skill index, or memory_skill_load):");
    lines.push(...skillLines);
  }
  return lines.join("\n");
}

// The fact_id a section line carries (`- [<id>] ...`); undefined for the
// handoff/skill/header lines, which are not fact lines. The prefix is the
// same shape the injector writes (`- [${f.fact_id}] ${f.content}`), so a
// line's own id is always the first bracketed number — content that happens
// to contain `- [123] ` later in the line does not shadow it.
export function factIdOfLine(line: string): number | undefined {
  const m = /^- \[(\d+)\] /.exec(line);
  return m ? Number(m[1]) : undefined;
}

/**
 * Apply a fact change to the session's injected fact lines so the section
 * stops carrying stale content (LIA-1100): memory_update passes the new
 * content (the line is replaced in place); remove/supersede/merge pass no
 * content (the line is retracted — the fact has left recall). The line keeps
 * its position, and the fact stays in seenFacts either way, so a retracted
 * line is not re-injected by the next run's dedupe. Returns true when a line
 * matched (the fact was in this session's section) — callers use it only for
 * debug visibility; a miss (the fact was never injected) is a no-op.
 *
 * pi re-renders the section from factLines on the next before_agent_start and
 * diffs it into a small patch message, so the change reaches the model on the
 * next run without disturbing the cached prefix of the unchanged lines. The
 * section is applied per run in pi (there is no mid-run section API), so a
 * correction made mid-run lands on the next run's context, not the current
 * run's — append-only was a dedupe choice here, not a pi constraint.
 */
export function applyFactChange(factLines: string[], factId: number, newContent?: string): boolean {
  const idx = factLines.findIndex((l) => factIdOfLine(l) === factId);
  if (idx < 0) return false;
  if (newContent === undefined) {
    factLines.splice(idx, 1);
  } else {
    factLines[idx] = `- [${factId}] ${newContent}`;
  }
  return true;
}

// --- dream marks (docs/dreaming.md) -----------------------------------------
// The settled handler records ONE mark per event type per session in the
// engine's dream queue (a dedicated SQLite file the CLI's `dream` verbs
// manage — not the memory store, never loose files on disk), drained by the
// offline dream pass. Both pi triggers are readable from the session entries:
//   repeated_tool_error — >= 2 failed tool results in the delta
//   user_correction — a NEW user message that STARTS with a correction cue

// The correction cues (spec: "Opencode mark triggers" — the shared spec):
// the message must start with one of them — case-insensitive, word
// boundary ("nope"/"not" are not cues; "no, that's wrong" is; a cue
// mid-message is not a cue).
const CORRECTION_CUES = /^\s*(no|stop|wrong|that's not|don't|never|instead)\b/i;

export function correctionCue(text: string): string | undefined {
  const m = CORRECTION_CUES.exec(text);
  return m ? m[1].toLowerCase() : undefined;
}

// --- per-session state ------------------------------------------------------

type SessionState = {
  // injection
  seenFacts: Set<number>;
  factLines: string[];
  seenSkills: Set<number>;
  skillLines: string[];
  lastSearched: string | null;
  lastSkillSearched: string | null;
  storeTotal: number | null; // < COLD_STORE_THRESHOLD after the first run: the section carries the bootstrap note
  injected: boolean; // one-shot mode: the session already got its push
  floorPending: boolean; // session-start floor not yet emitted
  floorFacts: { fact_id: number; content: string; tags?: string }[];
  synced: boolean; // skill-sync already run for this session
  // directory handoff (docs/handoff.md): the session-start load runs once
  // (handoffChecked, marked BEFORE the call — outage discipline); the rows
  // it read lead the section for the whole session (null = not loaded yet)
  handoffChecked: boolean;
  handoffRows: { content: string; age_days?: number; stale?: boolean }[] | null;
  // settled handler: every entry id seen by a previous settled pass —
  // the per-settle delta is what is new against this set (one tracker for
  // extraction, skill feedback, and dream marks; entries without ids are
  // always in the delta, bounded by the per-event dedupes below)
  seenEntryIds: Set<string>;
  skillFeedbackSent: Set<string>;
  dreamMarked: Set<string>;
};

function freshState(): SessionState {
  return {
    seenFacts: new Set(),
    factLines: [],
    seenSkills: new Set(),
    skillLines: [],
    lastSearched: null,
    lastSkillSearched: null,
    storeTotal: null,
    injected: false,
    floorPending: false,
    floorFacts: [],
    synced: false,
    handoffChecked: false,
    handoffRows: null,
    seenEntryIds: new Set(),
    skillFeedbackSent: new Set(),
    dreamMarked: new Set(),
  };
}

// --- the extension ----------------------------------------------------------

export function createTiberiusPi(pi: ExtensionAPI, optsIn: PiOptions = {}): () => void {
  const opts = optsIn;
  const engine = opts.engine ?? ["python3", "-m", "tiberius.cli"];
  const baseArgs = opts.db ? ["--db", opts.db] : [];
  const injectPerTurn = opts.injectPerTurn ?? true;
  const injectTop = Math.max(1, opts.injectTop ?? 4);
  const injectSessionCap = Math.max(1, opts.injectSessionCap ?? 20);
  const broadExtract = opts.broadExtract ?? false;
  const skillDirs = (opts.skillDirs ?? []).map(String).filter(Boolean);
  const skillsEnabled = skillDirs.length > 0;
  const skillsTop = Math.max(1, opts.skillsTop ?? 3);
  const skillsFloor = Math.max(1, opts.skillsFloor ?? 2);
  const dreamDb =
    typeof opts.dreamDb === "string" && opts.dreamDb
      ? process.env.HERMES_HOME
        ? opts.dreamDb.replace(/\$\{?HERMES_HOME\}?/g, process.env.HERMES_HOME)
        : opts.dreamDb
      : undefined;

  // The dream path rides the child's env (TIBERIUS_DREAM_DB — the resolution
  // resolve_dream_db_path already honors), never a subcommand-level flag:
  // --dream-db is a MAIN-parser option, and argparse refuses it after the verb
  // (the flag-form call exits 2 with usage — which every best-effort catch
  // swallowed: the settle dream marks were silently never recorded, and the
  // backup sweep's dream queue could not ride the snapshot). env stays
  // undefined when there is nothing to override, so the children otherwise
  // inherit the host env untouched.
  const envOverride: Record<string, string> = {};
  if (opts.pythonpath) envOverride.PYTHONPATH = opts.pythonpath;
  if (dreamDb) envOverride.TIBERIUS_DREAM_DB = dreamDb;
  const env = Object.keys(envOverride).length > 0 ? envOverride : undefined;

  const states = new Map<string, SessionState>();
  // Operator visibility into the best-effort paths (off by default; the
  // extension's stderr is the pi host console, where it belongs when on).
  const dbg = (msg: string, e?: unknown) => {
    if (process.env.TIBERIUS_PI_DEBUG) console.error(`[tiberius] ${msg}${e ? `: ${String(e)}` : ""}`);
  };
  // Scheduled backup sweep (docs/backup.md §Scheduled regime): session start
  // and every settle ask the engine whether a snapshot is due. The engine owns
  // the whole regime (dest/interval/keep resolve in the CLI from flags, env, or
  // the store's pi.json), so the hook stays a thin trigger and a missed tick is
  // harmless: the next start/settle re-checks the age. Fire-and-forget — a slow
  // or failed sweep never holds a session or a settle.
  const backupSweep = (): void => {
    // The dream queue rides the snapshot when the extension knows its path
    // (the verb's design: a backup is the store + the dream queue,
    // docs/backup.md) — the path reaches the engine via TIBERIUS_DREAM_DB in
    // the child's env, never a subcommand-level flag (see the env note above).
    runEngine(engine, baseArgs, ["backup-sweep"], undefined, env, BACKUP_SWEEP_TIMEOUT_MS)
      .then((r) => {
        const rep = r as { swept?: boolean; error?: string } | null;
        dbg(rep?.error ? `backup sweep error: ${rep.error}` : `backup sweep: ${rep?.swept ? "snapshotted" : "skipped (fresh)"}`);
      })
      .catch((e) => dbg("backup sweep failed", e));
  };
  const stateFor = (key: string): SessionState => {
    let st = states.get(key);
    if (!st) {
      for (const k of states.keys()) if (k !== key) states.delete(k);
      st = freshState();
      states.set(key, st);
    }
    return st;
  };
  const sessionKey = (ctx: ExtensionContext): string =>
    ctx.sessionManager.getSessionId() ?? "default";

  // A recall (or a by-id read) whose output is in the conversation marks
  // its facts as already-shown for this session, so the injector does not
  // re-surface them in the section (token duplication).
  const markShown = (
    ctx: ExtensionContext,
    factIds: number[],
    skillIds: number[] = [],
  ): void => {
    const st = stateFor(sessionKey(ctx));
    for (const id of factIds) st.seenFacts.add(id);
    for (const id of skillIds) st.seenSkills.add(id);
  };

  const resultText = (r: EngineResult | null, fallback: string): { text: string; isError: boolean } => {
    if (!r) return { text: fallback, isError: true };
    if (r.error) return { text: JSON.stringify(r), isError: true };
    return { text: JSON.stringify(r), isError: false };
  };

  // --- tools ----------------------------------------------------------------
  // The same operation surface as the Hermes provider and the OpenCode
  // plugin (skills/tiberius-usage/SKILL.md says how to use them well).
  // `--origin pi` marks rows written by this adapter (docs/provenance.md).

  const recallRows = (r: EngineResult | null): string =>
    JSON.stringify((r?.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category, trust: f.trust_score })));

  pi.registerTool({
    name: "memory_search",
    label: "Memory Search",
    description:
      "Search long-term local memory (facts about the user, the environment, projects, decisions, preferences). Call it before answering anything about the environment, the project, or user preferences, and before starting work a past decision may affect. Conversation context is not a substitute — stored facts may not be in it. The response carries a one-line \"note\" when there is a follow-up to act on (hits) or a retry suggestion (no matches) — act on it at the moment of the response.",
    promptSnippet: "Search long-term local memory (facts about the user, projects, decisions)",
    promptGuidelines: [
      "Use memory_search (or memory_probe for entity-named questions) before answering about the user, the environment, or project state — stored facts may not be in the conversation.",
    ],
    parameters: Type.Object({
      query: Type.String({ description: "Keywords for the fact you need" }),
      top: Type.Optional(Type.Integer({ description: "Max results (default 5)" })),
      since: Type.Optional(Type.String({ description: "Only facts created at or after: ISO date (UTC) or relative (30m/2h/7d/2w)" })),
      categories: Type.Optional(Type.Array(Type.String(), { description: "Category IN list (takes precedence over a single category), e.g. [\"user_pref\", \"project\"]" })),
      exclude_category: Type.Optional(Type.String({ description: "One category to drop from results (e.g. 'skill')" })),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const sinceArgs = params.since ? ["--since", String(params.since)] : [];
      const catArgs = Array.isArray(params.categories) && params.categories.length ? ["--categories", ...params.categories.map(String)] : [];
      const exArgs = params.exclude_category ? ["--exclude-category", String(params.exclude_category)] : [];
      const r = await callEngine(engine, baseArgs, ["search", String(params.query), ...catArgs, ...exArgs, ...sinceArgs, "--top", String(params.top ?? 5)], undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      // supplemental pass-through: the engine's one-line follow-up/retry note rides when
      // present, omitted when empty (the ARCHITECTURE.md supplemental-output pattern)
      if (r?.note) {
        const rows = (r.results ?? []).map((f) => ({ id: f.fact_id, content: f.content, category: f.category, trust: f.trust_score }));
        return { content: [{ type: "text", text: JSON.stringify({ results: rows, note: r.note }) }], details: undefined };
      }
      return { content: [{ type: "text", text: recallRows(r) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_brief",
    label: "Memory Brief",
    description:
      "Token-budgeted context pack for a task: search plus entity probe in one call, relevance-floored, whole facts only, within the budget — with the store's window marker (how many more matches exist). Use it when starting a task or briefing a fresh context (e.g. a subagent prompt) instead of several separate recall calls.",
    promptSnippet: "One-call token-budgeted memory context pack for a task",
    parameters: Type.Object({
      query: Type.String({ description: "The task or topic the context is for" }),
      budget: Type.Optional(Type.Integer({ description: "Token budget for the block (default 300)" })),
      since: Type.Optional(Type.String({ description: "Only facts created at or after: ISO date (UTC) or relative (30m/2h/7d/2w)" })),
      categories: Type.Optional(Type.Array(Type.String(), { description: "Category IN list for the search pool, e.g. [\"user_pref\", \"project\"]" })),
      exclude_category: Type.Optional(Type.String({ description: "One category to drop from the search pool (e.g. 'skill')" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const sinceArgs = params.since ? ["--since", String(params.since)] : [];
      const catArgs = Array.isArray(params.categories) && params.categories.length ? ["--categories", ...params.categories.map(String)] : [];
      const exArgs = params.exclude_category ? ["--exclude-category", String(params.exclude_category)] : [];
      const r: EngineResult = (await callEngine(engine, baseArgs, ["brief", String(params.query), ...catArgs, ...exArgs, ...sinceArgs, "--budget", String(params.budget ?? 300)], undefined, env)) ?? {};
      if (r.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      // A brief IS a recall, and its output is in the conversation: mark the
      // shown facts/skills as already-shown for this session so the
      // injector does not re-surface them in the section.
      markShown(ctx, (r.facts ?? []).map((f) => f.fact_id), (r.skills ?? []).map((s) => s.fact_id));
      return { content: [{ type: "text", text: renderBrief(r, String(params.query)) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_drift",
    label: "Memory Drift",
    description:
      "Two-sided plan/state pack for a project: its plan facts (purpose, invariants — the claims it set out to hold) against the state facts accumulated since the anchor, with per-claim echo markers. Use it when the question is 'is this project drifting from what it set out to do?' — read both sides and judge; the markers are hints, not verdicts. When the 'unbacked' line is present, those plan claims have no state echo in the window since the anchor: stale, unbuilt, or never recorded — verify before treating it as drift.",
    promptSnippet: "Plan-vs-state drift check for a project",
    parameters: Type.Object({
      project: Type.String({ description: "Project name (its plan facts are the 'plan'-tagged facts that name it)" }),
      since: Type.Optional(Type.String({ description: "State window start: ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w); default: the oldest plan fact ('since the plan was declared')" })),
      budget: Type.Optional(Type.Integer({ description: "Token budget for the block (default 300)" })),
      top: Type.Optional(Type.Integer({ description: "Candidate pool size per state-side recall (default 20)" })),
      support: Type.Optional(Type.Number({ description: "Min overlap coefficient for a state fact to count as an echo (default 0.15)" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const args = ["drift", String(params.project)];
      if (params.since) args.push("--since", String(params.since));
      args.push("--budget", String(params.budget ?? 300));
      if (params.top) args.push("--top", String(params.top));
      if (typeof params.support === "number") args.push("--support", String(params.support));
      const r: EngineResult = (await callEngine(engine, baseArgs, args, undefined, env)) ?? {};
      if (r.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      // A drift IS a recall (three underlying ones): mark the shown facts as
      // already-shown so the injector does not re-surface them.
      markShown(ctx, [
        ...((r.plan?.facts ?? []) as { fact_id: number }[]).map((f) => f.fact_id),
        ...((r.state?.facts ?? []) as { fact_id: number }[]).map((f) => f.fact_id),
      ]);
      return { content: [{ type: "text", text: renderDrift(r, String(params.project)) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_probe",
    label: "Memory Probe",
    description:
      "Recall ALL stored facts linked to an entity (a person, service, or project name). Pass entities (a list) for the union — facts linked to any of them.",
    promptSnippet: "Recall every stored fact linked to one or more entities",
    parameters: Type.Object({
      entity: Type.Optional(Type.String({ description: "One entity name" })),
      entities: Type.Optional(Type.Array(Type.String(), { description: "Several entity names: union — facts linked to any of them (takes precedence over entity)" })),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const names: string[] = (Array.isArray(params.entities) ? params.entities.map(String) : params.entity ? [String(params.entity)] : []).filter(Boolean);
      if (!names.length) return { content: [{ type: "text", text: JSON.stringify({ error: "entity or entities required" }) }], details: undefined, isError: true };
      const r = await callEngine(engine, baseArgs, ["probe", ...names], undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      return { content: [{ type: "text", text: recallRows(r) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_show",
    label: "Memory Show",
    description:
      "Read one stored fact by id: full content, entities, trust, and counts. Use before memory_update or memory_remove.",
    promptSnippet: "Read one stored fact by id",
    parameters: Type.Object({
      fact_id: Type.Integer({ description: "The id returned by a recall tool" }),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const r: EngineResult = (await callEngine(engine, baseArgs, ["show", String(params.fact_id)], undefined, env)) ?? {};
      const out = r.fact ?? { error: r.error ?? `fact_id ${params.fact_id} not found` };
      // Not a recall (the engine does not count it), but the full fact
      // content lands in the conversation: mark it as shown.
      if (r.fact) markShown(ctx, [params.fact_id]);
      return { content: [{ type: "text", text: JSON.stringify(out) }], details: undefined, isError: r.fact ? false : true };
    },
  });

  pi.registerTool({
    name: "memory_entities",
    label: "Memory Entities",
    description:
      "List entities with their linked-fact count and aliases — entity discovery for memory_probe / memory_related / memory_reason / memory_brief / memory_drift (they take an entity name; this lists the names). fact_count 0 is legal (orphaned entity).",
    promptSnippet: "List stored entities with linked-fact counts and aliases",
    parameters: Type.Object({
      top: Type.Optional(Type.Integer({ description: "Max entities (default 20)" })),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      // Output contract (docs/entities.md): a bare JSON array — the
      // engine's stdout is already the array, so pass it through.
      const r = await callEngine(engine, baseArgs, ["entities", "--top", String(params.top ?? 20)], undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      return { content: [{ type: "text", text: JSON.stringify(r ?? []) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_related",
    label: "Memory Related",
    description: "One hop out: facts that share entities with the given entity (what is connected to it).",
    promptSnippet: "One hop: facts connected to an entity",
    parameters: Type.Object({
      entity: Type.String({ description: "The entity name" }),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const r = await callEngine(engine, baseArgs, ["related", String(params.entity)], undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      return { content: [{ type: "text", text: recallRows(r) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_reason",
    label: "Memory Reason",
    description: "Compositional recall: facts linked to ALL of the given entities. Use for questions that span two or more.",
    promptSnippet: "Compositional recall: facts linked to ALL given entities",
    parameters: Type.Object({
      entities: Type.Array(Type.String(), { description: "Entity names the fact must relate to all of" }),
      top: Type.Optional(Type.Integer({ description: "Max results (default 5)" })),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const ents = params.entities.map(String);
      const r = await callEngine(engine, baseArgs, ["reason", ...ents, "--top", String(params.top ?? 5)], undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      return { content: [{ type: "text", text: recallRows(r) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_feedback",
    label: "Memory Feedback",
    description:
      "Rate a recalled fact after using it: helpful if it was accurate, unhelpful if outdated. Trains trust scores — call this after acting on a fact. Pass fact_ids (list) to rate several in one call; each bad id is reported, not raised.",
    promptSnippet: "Rate a recalled fact helpful/unhelpful (trains trust)",
    promptGuidelines: [
      "Use memory_feedback right after acting on a recalled fact — helpful if it was accurate, unhelpful if outdated; a rating deferred to 'later' doesn't happen.",
    ],
    parameters: Type.Object({
      fact_id: Type.Optional(Type.Integer({ description: "The id returned by a recall tool" })),
      fact_ids: Type.Optional(Type.Array(Type.Integer(), { description: "Fact ids to rate in one call (same rating). Mutually exclusive with fact_id." })),
      rating: Type.Union([Type.Literal("helpful"), Type.Literal("unhelpful")]),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const hasSingle = params.fact_id != null;
      const hasBatch = Array.isArray(params.fact_ids) && params.fact_ids.length > 0;
      if (hasSingle && hasBatch) return { content: [{ type: "text", text: JSON.stringify({ error: "provide fact_id OR fact_ids, not both" }) }], details: undefined, isError: true };
      if (!hasSingle && !hasBatch) return { content: [{ type: "text", text: JSON.stringify({ error: "provide fact_id or a non-empty fact_ids list" }) }], details: undefined, isError: true };
      const id = hasBatch ? params.fact_ids!.map((n: number) => String(n)).join(",") : String(params.fact_id);
      const r = await callEngine(engine, baseArgs, ["feedback", id, String(params.rating)], undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_add",
    label: "Memory Add",
    description:
      "Store one durable fact (a preference, decision, or project fact the user would expect to have you remember). One statement, present tense, no fluff.",
    promptSnippet: "Store one durable fact (preference, decision, project fact)",
    promptGuidelines: [
      "Use memory_add / memory_add_batch only for durable facts — one present-tense statement each; never secrets, tokens, or session state (that is memory_checkpoint's lane).",
    ],
    parameters: Type.Object({
      content: Type.String({ description: "The fact (one statement, present tense)" }),
      category: Type.Optional(Type.String({ description: "user_pref | project | general (default general)" })),
      tags: Type.Optional(Type.String({ description: "Comma-separated tags" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const args = ["add", String(params.content)];
      if (params.category) args.push("--category", String(params.category));
      if (params.tags) args.push("--tags", String(params.tags));
      args.push("--origin", "pi");
      // Project facet (docs/project-facet.md): stamped from the session cwd —
      // write-time only, never inferred at read time.
      const project = ctx?.cwd ? await resolveProject(String(ctx.cwd)) : undefined;
      if (project) args.push("--project", project);
      const r = await callEngine(engine, baseArgs, args, undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_add_batch",
    label: "Memory Add Batch",
    description:
      "Store several durable facts in one call (a session summary, a set of findings). One statement per item, present tense, no fluff. Returns {added, duplicates, fact_ids}.",
    promptSnippet: "Store several durable facts in one call",
    parameters: Type.Object({
      facts: Type.Array(Type.String(), { description: "Facts to store in one call (one statement each)" }),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const facts = Array.isArray(params.facts) ? params.facts : [];
      if (!facts.length) return { content: [{ type: "text", text: JSON.stringify({ error: "facts must be a non-empty array" }) }], details: undefined, isError: true };
      const args = ["add-batch", "--origin", "pi"];
      // Project facet (docs/project-facet.md): stamped from the session cwd —
      // write-time only, never inferred at read time.
      const project = ctx?.cwd ? await resolveProject(String(ctx.cwd)) : undefined;
      if (project) args.push("--project", project);
      const r = await callEngine(engine, baseArgs, args, JSON.stringify(facts), env);
      const { text, isError } = resultText(r, "engine call failed");
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_update",
    label: "Memory Update",
    description:
      "Update an existing fact in place: new content, tags, category, and/or a trust nudge. Prefer this over remove+add — it keeps the fact_id, entity links, and retrieval history.",
    promptSnippet: "Update a stored fact in place (keeps id and entity links)",
    parameters: Type.Object({
      fact_id: Type.Integer({ description: "The id of the fact to update" }),
      content: Type.Optional(Type.String({ description: "New full content (one statement, present tense)" })),
      tags: Type.Optional(Type.String({ description: "Comma-separated tags (replaces the current tags)" })),
      category: Type.Optional(Type.String({ description: "user_pref | project | tool | general" })),
      trust_delta: Type.Optional(Type.Number({ description: "Trust adjustment, e.g. 0.1 (clamped to 0..1)" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const args = ["update", String(params.fact_id)];
      if (params.content) args.push("--content", String(params.content));
      if (params.tags) args.push("--tags", String(params.tags));
      if (params.category) args.push("--category", String(params.category));
      if (typeof params.trust_delta === "number") args.push("--trust-delta", String(params.trust_delta));
      if (args.length === 2) return { content: [{ type: "text", text: JSON.stringify({ error: "nothing to update: pass content, tags, category, or trust_delta" }) }], details: undefined, isError: true };
      const r = await callEngine(engine, baseArgs, args, undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      // The fact changed: if this session injected it, replace the section
      // line so the next run carries the new content instead of the stale one
      // (the section is re-rendered from factLines; pi diffs it into a patch).
      if (!isError && typeof params.content === "string" && ctx) {
        applyFactChange(stateFor(sessionKey(ctx)).factLines, params.fact_id, params.content);
      }
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_remove",
    label: "Memory Remove",
    description:
      "Delete a fact by id — for facts that are wrong or obsolete. Prefer memory_update when only the content is outdated.",
    promptSnippet: "Delete a stored fact by id",
    parameters: Type.Object({
      fact_id: Type.Integer({ description: "The id to delete" }),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const r = await callEngine(engine, baseArgs, ["remove", String(params.fact_id)], undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      // The fact is gone: retract its section line so the next run does not
      // keep sending a fact that no longer exists in recall.
      if (!isError && ctx) {
        applyFactChange(stateFor(sessionKey(ctx)).factLines, params.fact_id);
      }
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_list",
    label: "Memory List",
    description:
      "Browse stored facts (find fact_ids to update or remove). Default order: trust, descending.",
    promptSnippet: "Browse stored facts (by trust, recency, retrieval, staleness)",
    parameters: Type.Object({
      category: Type.Optional(Type.String({ description: "user_pref | project | tool | general" })),
      since: Type.Optional(Type.String({ description: "Only facts created at or after — ISO (YYYY-MM-DD[ HH:MM:SS] UTC) or relative (30m/2h/7d/2w)" })),
      top: Type.Optional(Type.Integer({ description: "Max results (default 50)" })),
      order: Type.Optional(Type.Union([Type.Literal("trust"), Type.Literal("retrieval"), Type.Literal("recent"), Type.Literal("stale")], { description: "trust (default) | retrieval (most-recalled first) | recent (newest first) | stale (oldest-updated first)" })),
    }),
    async execute(_toolCallId, params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const args = ["list"];
      if (params.category) args.push("--category", String(params.category));
      if (params.since) args.push("--since", String(params.since));
      if (params.order) args.push("--order", String(params.order));
      args.push("--top", String(params.top ?? 50));
      const r = await callEngine(engine, baseArgs, args, undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      return { content: [{ type: "text", text: recallRows(r) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_stats",
    label: "Memory Stats",
    description:
      "Store orientation: total facts, entity count, category mix, trust buckets, and the stale hygiene count (low trust, old). Call once at session start or before a hygiene sweep (memory_contradict, bulk memory_remove). No input.",
    promptSnippet: "Store orientation: totals, category mix, trust buckets",
    parameters: Type.Object({}),
    async execute(_toolCallId, _params, signal) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      // Output contract (docs/stats.md): the aggregate object — pass the
      // engine's stdout through.
      const r = await callEngine(engine, baseArgs, ["stats"], undefined, env);
      if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
      return { content: [{ type: "text", text: JSON.stringify(r ?? {}) }], details: undefined };
    },
  });

  pi.registerTool({
    name: "memory_checkpoint",
    label: "Memory Checkpoint",
    description:
      "Session handoff: one active checkpoint per session (task/decisions/next as short lines). op 'set' (default) replaces the session's checkpoint with 'facts' (1-8 lines); 'show' reads it; 'clear' deletes it. session defaults to the current session. Set it at compaction or before ending a long task; the next session shows it instead of re-deriving state from prose (docs/checkpoint.md).",
    promptSnippet: "Session handoff checkpoint (set/show/clear)",
    parameters: Type.Object({
      op: Type.Optional(Type.Union([Type.Literal("set"), Type.Literal("show"), Type.Literal("clear")], { description: "set (default) | show | clear" })),
      session: Type.Optional(Type.String({ description: "Session id the checkpoint belongs to (default: the current session)" })),
      facts: Type.Optional(Type.Array(Type.String(), { description: "Checkpoint lines for op 'set' (1-8, one line each)" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const op = params.op ?? "set";
      // The model has no view of the session id — default it from the
      // current session instead of forcing the model to invent one.
      const session = (typeof params.session === "string" && params.session) || (ctx ? sessionKey(ctx) : "");
      if (!session) return { content: [{ type: "text", text: JSON.stringify({ error: "no session id: pass one explicitly" }) }], details: undefined, isError: true };
      const args = ["checkpoint", op, session];
      if (op === "set" && Array.isArray(params.facts)) args.push(...params.facts.map(String));
      const r = await callEngine(engine, baseArgs, args, undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_handoff",
    label: "Memory Handoff",
    description:
      "Directory handoff: one active handoff per working directory (1-8 short lines) — the cross-session sibling of memory_checkpoint. op 'set' (default) replaces the directory's handoff with 'facts'; 'show' reads it; 'clear' deletes it. scope defaults to the current working directory. Write it before ending a session so the next session in the same directory starts oriented without the old session id (docs/handoff.md).",
    promptSnippet: "Directory handoff (set/show/clear)",
    parameters: Type.Object({
      op: Type.Optional(Type.Union([Type.Literal("set"), Type.Literal("show"), Type.Literal("clear")], { description: "set (default) | show | clear" })),
      facts: Type.Optional(Type.Array(Type.String(), { description: "Handoff lines for op 'set' (1-8, one line each)" })),
      scope: Type.Optional(Type.String({ description: "Directory the handoff belongs to (default: the current working directory)" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const op = params.op ?? "set";
      const args = ["handoff", op];
      if (op === "set" && Array.isArray(params.facts)) args.push(...params.facts.map(String));
      // Scope defaults to the current working directory (the session's cwd
      // from the context — the same directory the session-start load reads).
      const scope = (typeof params.scope === "string" && params.scope) || (ctx?.cwd ? String(ctx.cwd) : "");
      if (scope) args.push("--scope", scope);
      const r = await callEngine(engine, baseArgs, args, undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_supersede",
    label: "Memory Supersede",
    description:
      "Replace a stale fact: inserts a replacement and hides the old one from recall (it stays readable via memory_show, with superseded_by/superseded_at). The old fact's entities are not inherited — put them in the new content if they matter (docs/supersede.md).",
    promptSnippet: "Replace a stale fact (old row hidden, stays readable)",
    parameters: Type.Object({
      fact_id: Type.Integer({ description: "The id of the fact to supersede" }),
      content: Type.String({ description: "Replacement statement (one fact, present tense; must differ from every existing fact)" }),
      tags: Type.Optional(Type.String({ description: "Comma-separated tags for the replacement" })),
      category: Type.Optional(Type.String({ description: "user_pref | project | tool | general" })),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const args = ["supersede", String(params.fact_id), String(params.content)];
      if (params.tags) args.push("--tags", String(params.tags));
      if (params.category) args.push("--category", String(params.category));
      args.push("--origin", "pi");
      const r = await callEngine(engine, baseArgs, args, undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      // The old fact is hidden from recall: retract its section line. The
      // replacement is a NEW fact_id, which joins the section on a later run.
      if (!isError && ctx) {
        applyFactChange(stateFor(sessionKey(ctx)).factLines, params.fact_id);
      }
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  pi.registerTool({
    name: "memory_merge",
    label: "Memory Merge",
    description:
      "Fold one fact into another (near-duplicate resolution): 'from' is deleted, its content concatenated onto 'into', trust = max, entities/tags = union — atomic, so no entity link is silently dropped (the hazard of update+remove). The 'into' fact_id survives (docs/merge.md). Use memory_update afterwards if you want a rewritten single statement.",
    promptSnippet: "Fold one fact into another (atomic near-duplicate resolution)",
    parameters: Type.Object({
      from_fact_id: Type.Integer({ description: "The fact to fold away (deleted; its content/entities/tags move onto 'into')" }),
      into_fact_id: Type.Integer({ description: "The surviving fact (its fact_id is returned with the merged row)" }),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
      const r = await callEngine(engine, baseArgs, ["merge", String(params.from_fact_id), String(params.into_fact_id)], undefined, env);
      const { text, isError } = resultText(r, "engine call failed");
      // The 'from' fact is deleted: retract its section line. The 'into' fact
      // survives (its content is the concatenation); merge is a rare
      // near-duplicate resolution, and the folded-away fact is the one that
      // leaves recall, so only its line is retracted here.
      if (!isError && ctx) {
        applyFactChange(stateFor(sessionKey(ctx)).factLines, params.from_fact_id);
      }
      return { content: [{ type: "text", text }], details: undefined, isError };
    },
  });

  if (skillsEnabled) {
    // Skill-catalog tools (skillDirs set): the escape hatch past the
    // per-run top-k, and the store-backed body loader. Pi indexes the
    // skillDirs natively (resources_discover), so a plain SKILL.md read
    // works too — memory_skill_load is the catalog path (it resolves
    // through the store and records usage feedback).
    pi.registerTool({
      name: "memory_skill_search",
      label: "Memory Skill Search",
      description:
        "Search the skill catalog (task-specific instruction documents) by keyword, for skills not in the injected skill block. Returns skill ids — load one by reading its SKILL.md (in the skill index) or via memory_skill_load.",
      promptSnippet: "Search the skill catalog for a task-specific skill",
      parameters: Type.Object({
        query: Type.String({ description: "Keywords for the relevant skill" }),
        top: Type.Optional(Type.Integer({ description: "Max results (default 5)" })),
      }),
      async execute(_toolCallId, params, signal) {
        if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
        const r = await callEngine(engine, baseArgs, ["search", String(params.query), "--category", "skill", "--top", String(params.top ?? 5)], undefined, env);
        if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
        return {
          content: [{
            type: "text",
            text: JSON.stringify((r?.results ?? []).map((f) => ({ id: skillIdOf(f), fact_id: f.fact_id, description: skillDescription(f.content) }))),
          }],
          details: undefined,
        };
      },
    });
    pi.registerTool({
      name: "memory_skill_load",
      label: "Memory Skill Load",
      description:
        "Load the full SKILL.md body of a catalog skill by its id (from the injected skill block or memory_skill_search). Resolves through the store (skill-dir tag) and records usage feedback for the catalog's learned ranking.",
      promptSnippet: "Load a catalog skill's full SKILL.md body by id",
      parameters: Type.Object({
        name: Type.String({ description: "Skill id" }),
      }),
      async execute(_toolCallId, params, signal) {
        if (signal?.aborted) return { content: [{ type: "text", text: "Cancelled" }], details: undefined };
        const name = String(params.name);
        // Skill catalogs are small: one list call resolves the skill-dir
        // tag (the store has no by-tag lookup — list is the public surface).
        const r = await callEngine(engine, baseArgs, ["list", "--category", "skill", "--top", "1000"], undefined, env);
        if (r?.error) return { content: [{ type: "text", text: JSON.stringify(r) }], details: undefined, isError: true };
        const f = (r?.results ?? []).find((x) => skillIdOf(x) === name);
        if (!f) return { content: [{ type: "text", text: JSON.stringify({ error: `skill ${name} not found in the catalog` }) }], details: undefined, isError: true };
        const dir = skillDirOf(f);
        if (!dir) return { content: [{ type: "text", text: JSON.stringify({ error: `skill ${name} has no skill-dir tag (was it added by skill-sync?)` }) }], details: undefined, isError: true };
        try {
          const body = readFileSync(join(dir, "SKILL.md"), "utf8");
          return { content: [{ type: "text", text: body.length > SKILL_BODY_MAX ? body.slice(0, SKILL_BODY_MAX) + "\n[truncated]" : body }], details: undefined };
        } catch (e) {
          return { content: [{ type: "text", text: JSON.stringify({ error: `cannot read ${dir}/SKILL.md: ${e instanceof Error ? e.message : String(e)}` }) }], details: undefined, isError: true };
        }
      },
    });
  }

  // --- native skill indexing (pi-specific) ----------------------------------
  // Pi discovers skills from configured locations; contributing the
  // skillDirs here is the BYO channel in pi's native form — the built-in
  // skill index covers them (OpenCode has no equivalent: its skill tool
  // rejects unindexed ids).
  pi.on("resources_discover", async () => {
    if (!skillsEnabled) return;
    return { skillPaths: skillDirs };
  });

  // --- session start: directory handoff load, skill-sync + trust floor -----
  pi.on("session_start", async (_event, ctx) => {
    backupSweep(); // scheduled backup catch-up (fire-and-forget; docs/backup.md)
    const st = stateFor(sessionKey(ctx));
    // Directory handoff (docs/handoff.md): load this directory's active
    // handoff once per session — the previous session's structured state,
    // surfaced at the top of the section on the first run without being
    // asked. Outage discipline: mark BEFORE the call (a down engine skips
    // the load rather than re-delaying every later session_start); the
    // section renders without the block.
    if (!st.handoffChecked) {
      st.handoffChecked = true;
      try {
        const hoArgs = ["handoff", "show"];
        if (typeof ctx?.cwd === "string" && ctx.cwd) hoArgs.push("--scope", ctx.cwd);
        const r = await runEngine(engine, baseArgs, hoArgs, undefined, env, INJECT_TIMEOUT_MS);
        st.handoffRows = (r?.results ?? []) as SessionState["handoffRows"];
      } catch (e) {
        dbg("handoff load failed", e);
      }
    }
    if (!skillsEnabled) return;
    if (st.synced) return;
    // Mark BEFORE the call (outage discipline): a down engine skips the
    // catalog for this session rather than re-delaying every dispatch.
    st.synced = true;
    try {
      await runEngine(engine, baseArgs, skillSyncArgs(skillDirs), undefined, env, INJECT_TIMEOUT_MS);
      // Session-start trust floor: proven workhorses stay visible every
      // session (top-N by trust — list orders by trust_score DESC). The
      // block is emitted on the first user run (it needs the section).
      const r = await runEngine(engine, baseArgs, ["list", "--category", "skill", "--top", String(skillsFloor)], undefined, env, INJECT_TIMEOUT_MS);
      st.floorFacts = (r?.results ?? []) as SessionState["floorFacts"];
      st.floorPending = st.floorFacts.length > 0;
    } catch {
      /* memory must never break session start */
    }
  });

  // --- per-run context injection ---------------------------------------------
  // before_agent_start fires once per user prompt (a run), before the model
  // dispatch. The `tiberius` section is cumulative and append-only per
  // session: pi diffs section changes against what the model already has
  // and patches only the delta (the cached prefix survives — the
  // cache-friendly path, vs. replacing the whole system prompt).

  // Cold-store signal: on the session's first user run, a nearly-empty store
  // means an empty search is a bootstrap opportunity, not irrelevance.
  // Best-effort — a failure just means no note.
  const noteColdStore = async (st: SessionState): Promise<void> => {
    try {
      const s = await runEngine(engine, baseArgs, ["stats"], undefined, env, INJECT_TIMEOUT_MS);
      if (typeof s?.total === "number" && s.total < COLD_STORE_THRESHOLD) st.storeTotal = s.total;
    } catch {
      /* no note on a downed engine */
    }
  };

  pi.on("before_agent_start", async (event, ctx) => {
    if (event.messageType !== "user") return;
    const query = (event.prompt ?? "").slice(0, 200).trim();
    if (!query) return;
    const st = stateFor(sessionKey(ctx));

    // The section is applied on EVERY user run — including the dedupe
    // early-returns below: pi diffs sections per event, so a run that
    // skips the apply makes pi DROP the cumulative section.
    const applySection = (): void => {
      const text = renderMemorySection(st.factLines, st.skillLines, st.storeTotal, renderHandoffLines(st.handoffRows));
      if (text) event.systemPromptOptions.sections["tiberius"] = text;
    };

    if (!injectPerTurn) {
      // One-shot: the session's first user message gets a single push.
      if (st.injected) {
        applySection();
        return;
      }
      st.injected = true; // mark before the call (outage discipline)
      try {
        // Skill rows come via the skill lane (floor + per-run search);
        // --exclude-category keeps them out of the fact lines.
        const r = await runEngine(engine, baseArgs, ["search", query, "--exclude-category", "skill", "--top", String(injectTop)], undefined, env, INJECT_TIMEOUT_MS);
        const room = Math.max(0, injectSessionCap - st.factLines.length);
        for (const f of freshInjectionFacts((r?.results ?? []) as { fact_id: number; content: string }[], st.seenFacts, Math.min(injectTop, room))) {
          st.seenFacts.add(f.fact_id);
          st.factLines.push(`- [${f.fact_id}] ${f.content}${ageMarker(f)}`);
        }
      } catch (e) {
        dbg("inject search failed", e);
      }
      await noteColdStore(st);
      if (st.floorPending) {
        st.floorPending = false;
        for (const f of st.floorFacts) {
          if (st.seenSkills.has(f.fact_id)) continue;
          st.seenSkills.add(f.fact_id);
          st.skillLines.push(`- ${skillIdOf(f)} — ${truncateText(skillDescription(f.content), SKILL_DESC_LIMIT)}`);
        }
      }
      applySection();
      return;
    }

    // Per-run: search only when the user message is new to this session
    // (queued/steered re-dispatches of the same prompt cost nothing).
    const firstRun = st.lastSearched === null;
    if (st.lastSearched === query) {
      applySection();
      return;
    }
    st.lastSearched = query;
    try {
      // Skill rows come via the skill lane; --exclude-category keeps them
      // out of the fact lines. The session cap bounds the append-only section.
      const r = await runEngine(engine, baseArgs, ["search", query, "--exclude-category", "skill", "--top", "10"], undefined, env, INJECT_TIMEOUT_MS);
      const room = Math.max(0, injectSessionCap - st.factLines.length);
      const fresh = freshInjectionFacts((r?.results ?? []) as { fact_id: number; content: string }[], st.seenFacts, Math.min(3, room));
      for (const f of fresh) {
        st.seenFacts.add(f.fact_id);
        st.factLines.push(`- [${f.fact_id}] ${f.content}${ageMarker(f)}`);
      }
    } catch (e) {
      dbg("per-run inject search failed", e);
    }
    if (firstRun) await noteColdStore(st);

    if (skillsEnabled) {
      // Session-start trust floor on the first user run.
      if (st.floorPending) {
        st.floorPending = false;
        for (const f of st.floorFacts) {
          if (st.seenSkills.has(f.fact_id)) continue;
          st.seenSkills.add(f.fact_id);
          st.skillLines.push(`- ${skillIdOf(f)} — ${truncateText(skillDescription(f.content), SKILL_DESC_LIMIT)}`);
        }
      }
      // Per-run ranked search, beside the facts search: the skills
      // relevant to THIS run.
      if (st.lastSkillSearched === query) {
        applySection();
        return;
      }
      st.lastSkillSearched = query;
      try {
        const r = await runEngine(engine, baseArgs, ["search", query, "--category", "skill", "--top", String(skillsTop)], undefined, env, INJECT_TIMEOUT_MS);
        const fresh = freshInjectionFacts((r?.results ?? []) as { fact_id: number; content: string; tags?: string }[], st.seenSkills, skillsTop);
        for (const f of fresh) {
          st.seenSkills.add(f.fact_id);
          st.skillLines.push(`- ${skillIdOf(f)} — ${truncateText(skillDescription(f.content), SKILL_DESC_LIMIT)}`);
        }
      } catch (e) {
        dbg("per-run skill search failed", e);
      }
    }

    applySection();
  });

  // --- session settle: extraction, skill feedback, dream marks ---------------
  // agent_settled is pi's final-idle signal (unlike agent_end, which fires
  // per low-level run before retries/continuations). Everything here is
  // best-effort and delta-scoped: a failure leaves the work for the next
  // settle, and extraction is idempotent (add dedupes on content).
  pi.on("agent_settled", async (_event, ctx) => {
    backupSweep(); // scheduled backup check (fire-and-forget; docs/backup.md)
    const key = sessionKey(ctx);
    const st = stateFor(key);
    let entries: SessionEntry[] = [];
    try {
      entries = ctx.sessionManager.getEntries() as SessionEntry[];
    } catch {
      return;
    }
    // The delta: entries new to this settled pass. All three passes below
    // (extraction, skill feedback, dream marks) scope to it.
    const delta = entries.filter(
      (e) => typeof e.id !== "string" || !st.seenEntryIds.has(e.id),
    );
    try {
      // 1) Statement extraction (user messages in the delta; idempotent —
      //    add dedupes on content).
      const fresh = freshUserEntries(delta, new Set());
      const msgs = fresh
        .map((e) => ({ role: "user", content: messageText(e.message) }))
        .filter((m) => m.content.length >= 10);
      if (msgs.length) {
        // Project facet (docs/project-facet.md): extracted rows carry the
        // session's project — write-time only, never inferred at read time.
        const project = ctx?.cwd ? await resolveProject(String(ctx.cwd)) : undefined;
        const res = await runEngine(
          engine,
          baseArgs,
          ["extract", "--origin", "pi", ...(broadExtract ? ["--broad"] : []), ...(project ? ["--project", project] : [])],
          JSON.stringify(msgs),
          env,
        );
        // Settle telemetry (docs/auto-extract.md, Telemetry): one line per settle
        // under TIBERIUS_PI_DEBUG, so a 0-broad-rows store is distinguishable from
        // "settle never ran" — the harvest count is visible either way.
        const added =
          res && typeof (res as { added?: unknown }).added === "number" ? (res as { added: number }).added : "?";
        dbg(`settle extract: ${msgs.length} user msg(s) -> ${added} added (broad=${broadExtract ? "on" : "off"})`);
      } else {
        dbg("settle: no fresh user messages to extract");
      }

      // 2) Skill usage feedback (docs/skill-retrieval.md §3): a skill whose
      //    SKILL.md was read (successfully) in the delta earns `feedback
      //    helpful` ONCE per session — the learned-ranking signal. Gated on
      //    skillDirs like the rest of the skill feature (zero behavior
      //    change is the contract).
      if (skillsEnabled) {
        const loads = skillLoadNames(delta);
        if (loads.length) {
          const freshLoads = [...new Set(loads)].filter((n) => !st.skillFeedbackSent.has(n));
          if (freshLoads.length) {
            try {
              const list = await runEngine(engine, baseArgs, ["list", "--category", "skill", "--top", "1000"], undefined, env);
              const byId = new Map<string, number>((list?.results ?? []).map((f) => [skillIdOf(f), f.fact_id]));
              for (const n of freshLoads) {
                const fid = byId.get(n);
                if (fid === undefined) continue; // load of an out-of-catalog skill — nothing to train
                await runEngine(engine, baseArgs, ["feedback", String(fid), "helpful"], undefined, env);
                // Mark only after a successful call: a failed settle
                // retries next time.
                st.skillFeedbackSent.add(n);
              }
            } catch (e) {
              dbg("skill feedback failed", e);
            }
          }
        }
      }

      // 3) Dream marks (docs/dreaming.md): the salient failures of the delta
      //    become one mark per event type per session in the engine's dream
      //    queue, for the offline dream pass to drain. An engine call
      //    (`dream mark`), best-effort, never breaking the session — a
      //    failed call leaves the event unmarked so the next settle
      //    retries. Gated on dreamDb: unset means zero behavior change.
      if (dreamDb) {
        // Turn id for the queue's idempotency key: the last entry id at
        // mark time — stable across a reload, so a re-mark after a lost
        // dedupe map upserts the same row.
        const turnID =
          [...entries].reverse().find((e) => typeof e.id === "string")?.id ?? `t${Date.now()}`;
        const markDream = async (ev: string, summary: string, evidence: string): Promise<boolean> => {
          try {
            await runEngine(engine, baseArgs, [
              "dream", "mark",
              "--source", "pi",
              "--session", key,
              "--event", ev,
              "--turn", turnID,
              "--summary", summary,
              "--evidence", evidence,
            ], undefined, env); // the dream path rides TIBERIUS_DREAM_DB in env, not a flag (see the env note)
            return true;
          } catch {
            return false;
          }
        };
        // repeated_tool_error: >= 2 failed tool calls in the delta.
        if (!st.dreamMarked.has("repeated_tool_error")) {
          const failed = failedToolEntries(delta);
          if (failed.length >= 2) {
            const names = [...new Set(failed.map((f) => f.name))].join(", ");
            const summary = `repeated tool errors (${failed.length} failed calls: ${names})`.replace(/\s+/g, " ").slice(0, 200);
            const evidence = failed.map((f) => `${f.name}: ${f.error}`).join("\n").slice(0, 1000);
            if (await markDream("repeated_tool_error", summary, evidence)) {
              st.dreamMarked.add("repeated_tool_error");
            }
          }
        }
        // user_correction: a NEW user message starting with a correction cue.
        if (!st.dreamMarked.has("user_correction")) {
          const corr = fresh.find((e) => correctionCue(messageText(e.message)));
          if (corr) {
            const text = messageText(corr.message);
            if (await markDream("user_correction", `user correction: ${text.replace(/\s+/g, " ").trim()}`.slice(0, 200), text.slice(0, 1000))) {
              st.dreamMarked.add("user_correction");
            }
          }
        }
      }

      // Remember every id this pass saw, so the NEXT pass's delta is only
      // what is new (marked after the passes: an entry must still count as
      // this pass's while it is being assessed; a failed engine call above
      // leaves its entries unmarked, so the next settle re-tries them —
      // bounded by the per-event dedupes and add's content dedupe).
      for (const e of entries) if (typeof e.id === "string") st.seenEntryIds.add(e.id);
    } catch (e) {
      dbg("settled pass failed", e);
    }
  });

  // --- session shutdown: promote the checkpoint, then kill in-flight engines --
  pi.on("session_shutdown", async (_event, ctx) => {
    // Directory handoff (docs/handoff.md): the session's checkpoint becomes
    // the directory's handoff — the next session in this directory starts
    // oriented without the old session id. BEFORE the kill loop: the promote
    // is an engine call. Best-effort with a short deadline (shutdown must
    // not stall the host): a session without a checkpoint is a no-op (the
    // scope's existing handoff survives), a down engine is skipped.
    try {
      const session = ctx ? sessionKey(ctx) : "";
      if (session) {
        const args = ["handoff", "promote", session];
        const scope = ctx && typeof ctx.cwd === "string" && ctx.cwd ? ctx.cwd : "";
        if (scope) args.push("--scope", scope);
        await callEngine(engine, baseArgs, args, undefined, env, PROMOTE_TIMEOUT_MS);
      }
    } catch { /* shutdown must never fail */ }
    for (const child of activeChildren) killEngineTree(child);
    activeChildren.clear();
  });

  // Return a teardown for programmatic hosts (tests, embedders).
  return () => {
    for (const child of activeChildren) killEngineTree(child);
    activeChildren.clear();
  };
}

// The pi extension entry point: resolve options, wire the extension.
export default function tiberiusPi(pi: ExtensionAPI): () => void {
  return createTiberiusPi(pi, loadPiOptions());
}
