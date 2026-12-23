// Types and small helpers for Memory, Learnings, Signals, Dreaming and
// Reviewing conversations. The server is the only source of state.
import { t } from "../i18n/en";

export type Learning = {
  id: number;
  path: string;
  kind: "add" | "correct" | "remove";
  title: string;
  /** A change to another learning: "retire" or "edit". Its title starts "Retire: " / "Edit: ". */
  change?: "retire" | "edit" | null;
  /** The title without that prefix, for showing. */
  label?: string;
  find_text?: string | null;
  new_text?: string | null;
  why?: string | null;
  level: "knowledge" | "manager";
  status: "pending" | "approved" | "rejected" | "withdrawn" | "retired" | "expired" | "joined";
  revision: number;
  digest: string;
  proposed_by: string;
  proposed_via: string;
  source: string;
  origin?: string | null;
  conversation_id?: string | null;
  decided_by?: string | null;
  decided_at?: number | string | null;
  note?: string | null;
  end_date?: number | null;
  undoes?: number | null;
  /** On an edit or a stop: how the learning it changes stands now. */
  target_status?: Learning["status"] | null;
  joined_into?: number | null;
  dream_run?: number | null;
  created_at: number | string;
  updated_at?: number | string;
  flags: Flag[];
  decision: string;
  files: "in_files" | "waiting" | "blocked" | "needs_review" | "kept" | null;
  can_review?: boolean;
  mine?: boolean;
  reaches?: string;
  eval_checks?: string;
  eval_check?: EvalCheck | null;
  diff?: string;
  changes?: Changes;
  revisions?: { revision: number; new_text?: string | null; at?: number; by?: string }[];
};

/** One line of a change: gone, new, around it, or "@" for lines left out. */
export type ChangeRow = { sign: "+" | "-" | " " | "@"; line: number | null; text: string };
export type Changes = {
  path: string;
  rows: ChangeRow[];
  added: number;
  removed: number;
  /** False: the file has changed, so the learning no longer applies. */
  fits: boolean;
  /** False: the note exists only as learnings, not in the agent's folder. */
  on_disk: boolean;
  file: "same" | "new" | "removed";
};

/** The same change taken back: what stopping a learning in use does. */
export function undoOf(c: Changes): Changes {
  const rows: ChangeRow[] = [];
  for (let i = 0; i < c.rows.length; ) {
    let j = i;
    while (c.rows[j]?.sign === "-" || c.rows[j]?.sign === "+") j++;
    const block = c.rows.slice(i, j);
    rows.push(...block.filter((r) => r.sign === "+").map((r) => ({ ...r, sign: "-" as const })));
    rows.push(...block.filter((r) => r.sign === "-").map((r) => ({ ...r, sign: "+" as const })));
    if (j < c.rows.length) rows.push(c.rows[j]);
    i = j + 1;
  }
  return { ...c, rows, added: c.removed, removed: c.added, file: c.file === "new" ? "removed" : c.file === "removed" ? "new" : "same" };
}

export type EvalCheck = {
  revision?: number;
  at?: number;
  summary?: { ran: number; errored: number; skipped: number; better: number; worse: number; same: number };
  cases?: { case: string; before?: { passed: boolean }; after?: { passed: boolean }; changed?: boolean; confirmed?: boolean; runs?: number; error?: string }[];
  skipped?: { case: string; reason: string }[];
  tools?: string;
};

export type TryResult = { answer: string; model?: string; saved: boolean; not_available: string[]; note: string };

export type InboxItem = (Learning & { type: "learning" }) | ({ type: "hub_change"; id: number; title: string; status: string; paths: string[]; proposed_by: string; created_at: string });

export type Switch = { key: string; label: string; help: string; on: boolean; default: boolean; updated_by: string | null; updated_at: number | null };

export type Publish = {
  on: boolean;
  where: string;
  mode: string;
  branch: string | null;
  /** Approved learnings and agent changes not in the files yet. */
  waiting: number;
  /** Learnings stay in the agent only: publishing is off, or no Git folder. A choice, not a problem. */
  kept?: boolean;
  /** The last try could not save. Never set when kept. */
  stuck?: boolean;
  /** How Git signs in: "token", "machine" (this machine's own Git login) or null. */
  login?: string | null;
  /** Set while approved changes are out for review and not in the files yet. */
  waiting_for_merge?: object | null;
  last: { at?: number; state?: string; problem?: string | null } | null;
  push_setting_ignored?: boolean;
  attempts?: { at: number; state: string; problem?: string | null }[];
};

export type Nudge = { corrections: number; people: number; text: string } | null;

export type LearningSettings = { switches: Switch[]; can_change: boolean; publish: Publish; database: string; dreaming_nudge: Nudge };

export type MemoryEntry = {
  id: number;
  text: string;
  origin: string;
  conversation_id: string | null;
  message_id: string | null;
  status: string;
  replaced_by: number | null;
  revision: number;
  created_at: number;
  updated_at: number;
};

export type Signal = {
  id: number;
  kind: string;
  conversation_id: string | null;
  message_id: string | null;
  note: string | null;
  topic: string | null;
  status: string;
  created_at: number;
  email?: string;
};

export type Offer = {
  id: number;
  moment: string;
  target: "me" | "everyone";
  path: string;
  kind: string;
  find_text?: string | null;
  new_text: string;
  why?: string | null;
  digest: string;
  status: string;
  learning_id?: number | null;
};

export type HistoryRow = {
  id: number;
  at: number;
  actor: string;
  via: string;
  credential: string | null;
  action: string;
  kind: string;
  target: string | null;
  refused: boolean;
  detail: Record<string, unknown> | null;
  /** The learning's, setting's or agent change's name as it was then. */
  title?: string | null;
  /** A learning's file, and the lines this took out and put in, as they stood then. */
  path?: string;
  change?: "edit" | "retire" | null;
  lines?: ChangeRow[];
};

export type DreamStatus = {
  on: boolean;
  schedule: string;
  last_run: DreamRun | null;
  next_due: number | null;
  paused_until: number | null;
  nudge: Nudge;
  waiting_proposals: number;
  /** The run in progress, if any. It can run while the schedule is off (Run now). */
  running?: DreamRun | null;
  questions?: { topic: string; question: string }[];
  limits: { max_chats: number; max_model_calls: number; min_incidents: number; min_people: number; evidence_days: number; min_score?: number };
};

export type DreamTopic = { topic: string; seen: number; people: number; need_seen: number; need_people: number; ready: boolean; chat?: string | null;
  /** Evidence strength 0 to 1 against the bar, and what it rests on. An older run has none. */
  score?: number; need_score?: number; reasons?: string[];
  /** What became of the learning about it since the run. None: still open. */
  state?: "proposed" | "approved" | "rejected"; learning_id?: number; learning?: string };

export type DreamRun = {
  id: number;
  state: string;
  scope?: string;
  /** The one subject it was asked to look at, if any. */
  focus?: string | null;
  /** preview | manual | weekly | chat. An older server sends none: read it from dry_run. */
  kind?: string;
  dry_run?: boolean;
  chats_read?: number;
  model_calls?: number;
  requested_by?: string;
  started_at?: number | null;
  finished_at?: number | null;
  created_at?: number;
  problem?: string | null;
  summary?: {
    result?: string;
    /** `status` is the learning's status now, not on the day of the run. */
    proposed?: { learning_id: number; topic?: string; title?: string; status?: Learning["status"] | null }[];
    questions?: { topic: string; question: string }[];
    progress?: string[];
    topics_ready?: string[];
    would_make_model_calls?: number;
    would_read_chats?: number;
    model_calls?: number;
    new?: { signals?: number; chats?: number };
    /** Each topic's corrections and people against the bar. An older run has only `progress`. */
    topics?: DreamTopic[];
  } | null;
};

export type ReviewChat = { id: string; title: string; owner: string; source: string | null; updated_at: number; messages: number; preview: string };

export type ReviewLogRow = { id: number; at: number; reviewer: string; via: string; credential: string | null; action: string; query: string | null; conversations: string[]; messages: number; admin?: boolean };

/** "5 Dec", with today and yesterday as words. whenFull gives the exact time for a title. */
export function when(v: number | string | null | undefined): string {
  const d = toDate(v);
  if (!d) return v === null || v === undefined ? "" : String(v);
  const day = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = Math.round((day(new Date()) - day(d)) / 86_400_000);
  if (diff === 0) return t.dates.today;
  if (diff === 1) return t.dates.yesterday;
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", ...(sameYear ? {} : { year: "numeric" }) });
}

/** "today 14:05": for logs, where many rows share a day. */
export function whenAt(v: number | string | null | undefined): string {
  const d = toDate(v);
  if (!d) return when(v);
  return `${when(v)} ${d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}`;
}

export function whenFull(v: number | string | null | undefined): string {
  const d = toDate(v);
  return d ? d.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "";
}

function toDate(v: number | string | null | undefined): Date | null {
  if (v === null || v === undefined || v === "") return null;
  const d = typeof v === "number" ? new Date(v * 1000) : new Date(v);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** Text cut to `max` characters at a word boundary, with an ellipsis. Show the full text as a tooltip. */
export function clip(text: string, max = 90): string {
  const s = text.replace(/\s+/g, " ").trim();
  if (s.length <= max) return s;
  let cut = s.slice(0, max - 1);
  const space = cut.lastIndexOf(" ");
  if (space > max / 2) cut = cut.slice(0, space);
  return `${cut.replace(/[\s,.;:-]+$/, "")}…`;
}

/** Markdown as one plain line, for a preview. Marks go only in pairs and code
 *  keeps every character, like the server's titles (learnings/checks.py). */
export function plainLine(text: string): string {
  const code: string[] = [];
  return text
    .replace(/(?<!`)(`+)(?!`)([^\n]+?)(?<!`)\1(?!`)/g, (_, _ticks, inner: string) => `\u0000${code.push(inner) - 1}\u0000`)
    .replace(/^\s*(?:>(?!\s*[\d=])\s*|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)+/gm, "")
    .replace(/(?<!\w)!?\[([^\]]*)\]\([^()\s]*\)/g, "$1")
    .replace(/\*\*(?=\S)(.+?)(?<=\S)\*\*/g, "$1")
    .replace(/(?<!\w)__(?=\S)(?!\w+__(?:\.\w|\())(.+?)(?<=\S)__(?!\w)/g, "$1")
    .replace(/(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])/g, "$1")
    .replace(/(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)/g, "$1")
    .replace(/\u0000(\d+)\u0000/g, (_, n: string) => code[Number(n)])
    .replace(/\s+/g, " ")
    .trim();
}

/** The learning in ``items`` that a change finally changes (itself when it changes nothing listed). */
function rootIn(byId: Map<number, Learning>, c: Learning): number {
  let cur = c;
  const seen = new Set<number>();
  while (cur.undoes && byId.has(cur.undoes) && !seen.has(cur.id)) {
    seen.add(cur.id);
    cur = byId.get(cur.undoes)!;
  }
  return cur.id;
}

/** Every change waiting on learning ``id``, oldest first. */
export function waitingOn(items: Learning[], id: number): Learning[] {
  const byId = new Map(items.map((c) => [c.id, c]));
  return items.filter((c) => c.undoes && c.status === "pending" && c.id !== id && rootIn(byId, c) === id);
}

/** Edits and stops of learning ``id`` already decided (approved, rejected, withdrawn), newest first. */
export function decidedOn(items: Learning[], id: number): Learning[] {
  const byId = new Map(items.map((c) => [c.id, c]));
  return items
    .filter((c) => c.undoes && c.status !== "pending" && c.id !== id && rootIn(byId, c) === id)
    .sort((a, b) => b.id - a.id);
}

/** The rows of the Learnings list. What this person can decide (``toReview``) is
 *  in To review and nowhere else. A decided edit or stop is history of the
 *  learning it changed, which already shows the result. One still waiting for
 *  somebody else, or whose learning isn't in the list, keeps its own row, so
 *  the person who asked for it can find it. */
export function listRows(items: Learning[], toReview: number[]): Learning[] {
  const listed = new Set(items.map((c) => c.id));
  const review = new Set(toReview);
  return items.filter((c) => (c.status === "pending" ? !review.has(c.id) : !(c.undoes && listed.has(c.undoes))));
}

/** What a row's status means for the learning: an approved stop has stopped it,
 *  and an approved edit is in use only while the learning it edited is. */
export function shownStatus(c: Pick<Learning, "status" | "change" | "target_status">): string {
  if (c.status !== "approved" || !c.change) return c.status;
  return c.change === "retire" ? "retired" : c.target_status ?? c.status;
}

/** When a learning last changed: its decision, or an edit approved after it. */
export function changedAt(c: Pick<Learning, "decided_at" | "updated_at" | "created_at">): number | string {
  const time = (v: number | string | null | undefined) => toDate(v)?.getTime() ?? 0;
  const [a, b] = [c.decided_at, c.updated_at];
  return (time(b) > time(a) ? b : a) ?? c.created_at;
}

/** The status word and its colour, the same on the list, a learning, chat lines and History. */
export function statusTone(status: string): "ok" | "warn" | "bad" | "muted" {
  return status === "approved" ? "ok" : status === "pending" ? "warn" : status === "rejected" ? "bad" : "muted";
}

/** What Dreaming run this was: an older server sends no kind. */
export const runKind = (r: DreamRun) => r.kind ?? (r.dry_run || r.summary?.result === "dry run" ? "preview" : r.requested_by === "hubzoid-dreaming" ? "weekly" : "manual");

/** "ana@example.org" reads as "ana". A name stays a name. */
export function shortName(who: string | null | undefined): string {
  if (!who) return "";
  const at = who.indexOf("@");
  return at > 0 ? who.slice(0, at) : who;
}

/** A tool result's card, as the chat stores it: {status: "ok", learning | memory | signal | offer}. */
export function cardPayload(result: unknown): Record<string, unknown> | null {
  let r = result;
  if (typeof r === "string" && r.startsWith("{")) {
    try {
      r = JSON.parse(r);
    } catch {
      return null;
    }
  }
  if (!r || typeof r !== "object") return null;
  const o = r as Record<string, unknown>;
  if (o.learning && typeof (o.learning as { id?: unknown }).id === "number") return o;
  if (o.memory && typeof o.memory === "object") return o;
  if (o.signal && typeof o.signal === "object") return o;
  if (o.offer && typeof o.offer === "object") return o;
  return null;
}

/** A warning the server attaches to a learning: personal data, instruction-like text or outside content. */
export type Flag = string | { kind: string; detail: string };
export const flagText = (flags: Flag[]) => flags.map((f) => (typeof f === "string" ? f : f.detail)).join(", ");

/** Kept by this person's own decision a moment ago: Undo takes it back at once. */
export const justKept = (item: Learning) => {
  const at = typeof item.decided_at === "number" ? item.decided_at * 1000 : Date.parse(String(item.decided_at ?? ""));
  return item.status === "approved" && !!item.mine && item.decided_by === item.proposed_by && Date.now() - at < 10 * 60_000;
};

/** One plain line on what a change does, for a list: "Changes 8 lines in pricing.md". */
export function whatChanges(rows: ChangeRow[] | undefined, path: string | null | undefined, file?: Changes["file"]): string {
  const W = t.learning.whatChanges;
  const name = (path ?? "").split("/").pop() || (path ?? "");
  const lines = (rows ?? []).filter((r) => (r.sign === "+" || r.sign === "-") && r.text.trim());
  const added = lines.filter((r) => r.sign === "+").length;
  const removed = lines.length - added;
  if (!lines.length || !name) return "";
  if (file === "removed") return W.goneFile(name);
  if (file === "new") return W.newFile(added, name);
  const line = lines[0].line ?? null;
  // "Changes" only when the removed and added lines sit together; apart, they are a removal and an addition.
  const together = lines.every((r, i) => i === 0 || r.line == null || lines[i - 1].line == null || Math.abs((r.line ?? 0) - (lines[i - 1].line ?? 0)) <= 1);
  if (added && removed && together) return W.change(Math.max(added, removed), line, name);
  if (added && removed) return W.mixed(added, removed, name);
  return added ? W.add(added, line, name) : W.remove(removed, line, name);
}
