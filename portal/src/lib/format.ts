import type { AuditRow, Permission } from "../api";

// ---- time ------------------------------------------------------------------

/** Accepts epoch seconds, epoch milliseconds or an ISO string. */
export function parseTime(value: number | string | null | undefined): Date | null {
  if (value == null || value === "") return null;
  const date =
    typeof value === "number"
      ? new Date(value < 1e12 ? value * 1000 : value)
      : new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** An ISO string with no timezone marker (no Z, no ±hh:mm). Historical audit
 *  lines were written with the server's local clock and no offset; we must not
 *  silently reinterpret those as the viewer's local time. */
function isNaiveIso(value: number | string | null | undefined): value is string {
  return (
    typeof value === "string" &&
    /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(value) &&
    !/([zZ]|[+-]\d{2}:?\d{2})$/.test(value)
  );
}

/** "23 Dec 2026, 18:36:25 GMT+5:30": one readable form everywhere (the
 *  same day-month order as the rest of Settings), with the viewer's zone so
 *  timestamps recorded in UTC are never mistaken for local time. */
export function formatTime(value: number | string | null | undefined) {
  // Naive timestamp: show the recorded wall clock as-is, labelled, never converted.
  if (isNaiveIso(value)) return `${value.replace("T", " ")} (server time)`;
  const date = parseTime(value);
  if (!date) return "—";
  const day = date.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
  const time = date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false, timeZoneName: "short" });
  return `${day}, ${time}`;
}

/** "23 Dec, 18:36" (the year only when it isn't this year): the short form
 *  under a relative time in a table. The full time is formatTime. */
export function compactTime(value: number | string | null | undefined, now = new Date()) {
  if (isNaiveIso(value)) return formatTime(value);
  const date = parseTime(value);
  if (!date) return "—";
  const sameYear = date.getFullYear() === now.getFullYear();
  const day = date.toLocaleDateString("en-GB", { day: "numeric", month: "short", ...(sameYear ? {} : { year: "numeric" }) });
  const time = date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false });
  return `${day}, ${time}`;
}

export function relativeTime(
  value: number | string | null | undefined,
  now = Date.now(),
) {
  // No trustworthy instant for a naive timestamp — show the labelled wall clock
  // rather than a misleading "2 hours ago".
  if (isNaiveIso(value)) return formatTime(value);
  const date = parseTime(value);
  if (!date) return "—";
  const seconds = Math.round((date.getTime() - now) / 1000);
  const abs = Math.abs(seconds);
  const units: [number, Intl.RelativeTimeFormatUnit][] = [
    [60, "second"],
    [3600, "minute"],
    [86400, "hour"],
    [604800, "day"],
    [2629800, "week"],
    [31557600, "month"],
  ];
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  let divisor = 1;
  let unit: Intl.RelativeTimeFormatUnit = "year";
  for (const [limit, name] of units) {
    if (abs < limit) {
      unit = name;
      break;
    }
    divisor = limit;
  }
  if (unit === "year") divisor = 31557600;
  return rtf.format(Math.round(seconds / divisor), unit);
}

export function formatDuration(ms: number | null | undefined) {
  if (ms == null) return "—";
  // Clocks on two machines can disagree by a little: never show a negative time.
  if (ms < 0) return "under 1 s";
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1000);
  return `${minutes} min ${seconds} s`;
}

// ---- names -----------------------------------------------------------------

export const EVERYONE = "*";
export const ORG = "*";
export const USE_HUB = "use_hub";
export const MANAGE_ACCESS = "manage_access";

export const humanize = (s: string) =>
  s.replaceAll("-", " ").replaceAll("_", " ");

/** A workflow's name as people read it when its title isn't at hand:
 *  "daily_sales" reads "Daily sales", "md:price-list-backup" "Price list backup". */
export const workflowTitle = (name: string) =>
  // "hz_" marks Hubzoid's own built-in workflows: the prefix isn't part of the name.
  humanize(name.replace(/^md:/, "").replace(/^hz_/, "")).replace(/^\w/, (c) => c.toUpperCase());

export const isService = (subject: string) => subject.startsWith("workflow:");


/** A person's readable name; falls back to the identity itself. */
export function personName(subject: string, display?: string | null) {
  if (subject === EVERYONE) return "Everyone signed in";
  if (display && display.trim() && display.trim() !== subject) return display;
  return subject;
}

export function initials(subject: string, display?: string | null) {
  if (subject === EVERYONE) return "All";
  if (isService(subject)) return "⚙";
  const name = personName(subject, display);
  // Letters and digits only, so "Owner (test)" gives "OT", not "O(".
  const words = name.replace(/@.*/, "").split(/[^\p{L}\p{N}]+/u).filter(Boolean);
  return words
    .slice(0, 2)
    .map((w) => w[0]!.toUpperCase())
    .join("");
}

/** A subject may be an email or a `workflow:<function>` service identity. */
export function validateSubject(raw: string): string | null {
  const value = raw.trim().toLowerCase();
  if (!value) return "Enter an email address.";
  if (value === EVERYONE) return "Access for everyone signed in can’t be granted. Add people by name.";
  if (/^workflow:(?:md:)?[a-z0-9_.-]+$/.test(value)) return null;
  if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value)) return null;
  return "Enter a valid email address.";
}

export const normalizeSubject = (raw: string) => raw.trim().toLowerCase();

export type Catalog = Record<string, Permission>;

export function toCatalog(permissions: Permission[] | undefined): Catalog {
  const out: Catalog = {};
  for (const p of permissions ?? []) out[p.permission] = p;
  return out;
}

export function capabilityLabel(
  permission: string,
  catalog?: Catalog | null,
) {
  if (catalog?.[permission]) return catalog[permission].label;
  if (permission === USE_HUB) return "Use this agent";
  if (permission === MANAGE_ACCESS) return "Agent manager";
  return humanize(permission).replace(/^\w/, (c) => c.toUpperCase());
}

// ---- capability groups -------------------------------------------------------

/** Drawer sections in display order. Presentation only: grants never change. */
export const CAPABILITY_GROUPS = [
  { key: "hub", title: "Using this agent" },
  { key: "learning", title: "Learning" },
  { key: "restricted", title: "Restricted tools" },
  { key: "connectors", title: "Connectors" },
  { key: "workflows", title: "Workflows" },
  { key: "admin", title: "Administration" },
  { key: "tools", title: "Built-in tools" },
  { key: "obsolete", title: "No longer available" },
] as const;

/** The group a capability belongs to. An older catalogue has no groups, so
 *  the built-in ids are placed by name and everything else is restricted. */
export function capabilityGroup(p: Pick<Permission, "permission" | "group" | "obsolete">): string {
  if (p.obsolete) return "obsolete";
  if (p.group && CAPABILITY_GROUPS.some((g) => g.key === p.group)) return p.group;
  if (p.permission === USE_HUB) return "hub";
  if (p.permission === MANAGE_ACCESS) return "admin";
  if (p.permission === "curator") return "tools";
  if (["suggest_learnings", "review_learnings", "review_conversations"].includes(p.permission)) return "learning";
  if (p.permission.startsWith("connector_")) return "connectors";
  return p.group ? "tools" : "restricted";
}

/**
 * The drawer's sections for one person: catalogue order within fixed groups,
 * empty groups left out. Obsolete grants appear only for someone who holds
 * them; a held id missing from the catalogue (an older bridge) counts too.
 */
export function groupCapabilities(permissions: Permission[], held: string[]) {
  const known = new Set(permissions.map((p) => p.permission));
  const rows: Permission[] = [
    ...permissions.filter((p) => !p.obsolete || held.includes(p.permission)),
    ...held
      .filter((p) => !known.has(p))
      .map((p) => ({
        permission: p,
        label: capabilityLabel(p),
        description: "This capability no longer exists in this agent. You can remove it, but it can’t be granted again.",
        sensitive: false,
        obsolete: true,
      })),
  ];
  return CAPABILITY_GROUPS.map((g) => ({
    ...g,
    items: rows.filter((p) => capabilityGroup(p) === g.key),
  })).filter((g) => g.items.length > 0);
}

/** Sub-headings inside a group, in display order after the unsectioned rows
 *  (hubzoid/capabilities.py SECTIONS). Presentation only, like the groups. */
export const CAPABILITY_SECTIONS = [
  { key: "chat", title: "Chat features" },
  { key: "from_chat", title: "From chat" },
  { key: "sharing", title: "Sharing" },
  { key: "assistants", title: "Assistants" },
  { key: "workflows", title: "Workflows" },
] as const;

/**
 * One group's rows split by section: the unsectioned block first (key and
 * title ""), then each known section in order, empty ones left out. A section
 * this Console doesn't know (an older or newer bridge) reads as unsectioned.
 * Input order is kept inside each block.
 */
export function splitSections<T extends Pick<Permission, "section">>(items: T[]) {
  const known = (s?: string) => CAPABILITY_SECTIONS.some((k) => k.key === s);
  return [
    { key: "", title: "", items: items.filter((p) => !known(p.section)) },
    ...CAPABILITY_SECTIONS.map((s) => ({ key: s.key, title: s.title, items: items.filter((p) => p.section === s.key) })),
  ].filter((s) => s.items.length > 0);
}

/** Can be granted: current, and not included with Use this agent. */
export const isGrantable = (p?: Permission) => !!p && !p.obsolete && p.default !== "included";

const SURFACE_NAMES: Record<string, string> = {
  chat: "chat",
  mcp: "assistants over MCP",
  workflow: "workflows",
};

/** Help text for where a capability acts and whether it can run yet. */
export function capabilityNotes(p: Permission): string[] {
  const notes: string[] = [];
  const where = (p.surfaces ?? []).map((s) => SURFACE_NAMES[s] ?? s);
  if (where.length) notes.push(`Works in ${where.join(" and ")}.`);
  if (p.obsolete) return notes;
  if (p.available === false)
    notes.push(
      p.status === "Turned off for this agent"
        ? "Off here until an operator turns it on."
        : p.default === "included"
          ? `${p.status || "Not configured"}: can’t run until an operator adds its settings.`
          : `${p.status || "Not configured"}: grantable, but can’t run until an operator adds its settings.`,
    );
  else if (p.available === null)
    notes.push("Not checked: its settings may be in a secret.");
  return notes;
}

// ---- statuses --------------------------------------------------------------

type Presentation = { label: string; color: string; hint: string };

export function accountStatus(status: string): Presentation {
  switch (status) {
    case "active":
      return { label: "Active", color: "green", hint: "Signed up and approved in the chat app." };
    case "awaiting-signup":
      return {
        label: "Not signed up yet",
        color: "default",
        hint: "Access is ready; it applies once they sign up with this email.",
      };
    case "pending-approval":
      return {
        label: "Awaiting approval",
        color: "gold",
        hint: "Signed up, but an administrator has not approved the account yet.",
      };
    case "blocked":
      return { label: "Blocked", color: "red", hint: "All agent access is suspended." };
    case "disabled":
      return {
        label: "Turned off by directory",
        color: "red",
        hint: "Your company directory turned this account off. Turn them back on there.",
      };
    case "service":
      return { label: "Legacy service identity", color: "default", hint: "Created before workflows ran as user accounts; its access is kept." };
    case "everyone":
      return { label: "Public", color: "purple", hint: "Applies to everyone who can sign in." };
    default:
      return { label: humanize(status), color: "default", hint: "" };
  }
}

export function personStatus(p: {
  subject: string;
  blocked: boolean;
  owui_id: string | null;
  pending: number | boolean;
}) {
  if (p.blocked) return "blocked";
  if (isService(p.subject)) return "service";
  if (!p.owui_id) return "awaiting-signup";
  if (p.pending) return "pending-approval";
  return "active";
}

export function workflowState(state: string): Presentation {
  switch (state) {
    case "definition-disabled": return { label: "Off", color: "default", hint: "Turned off in its file." };
    case "scheduled":
      return { label: "Scheduled", color: "green", hint: "The scheduler is running and will fire this on time." };
    case "manual":
      return { label: "Manual", color: "default", hint: "Runs only when started." };
    case "event":
      return { label: "On webhook", color: "green", hint: "Runs when its webhook receives an event." };
    case "paused":
      return {
        label: "Paused",
        color: "orange",
        hint: "Paused by an operator. CLI: hubzoid schedule resume.",
      };
    case "disabled":
      return { label: "Schedules off", color: "default", hint: "Off for this deployment." };
    case "schedules_off":
      return { label: "Schedules off", color: "orange",
               hint: "This server runs no timetables (HUBZOID_SCHEDULES). Webhooks and manual runs work." };
    case "stale":
      return {
        label: "Scheduler stopped",
        color: "red",
        hint: "Scheduled runs wait until it restarts.",
      };
    case "error":
      return { label: "Definition error", color: "red", hint: "The workflow could not be loaded." };
    default:
      return { label: humanize(state), color: "default", hint: "" };
  }
}

/** A check's result in words (Setup checks and Health): "warn" reads "Warning". */
export function checkStatus(status: string): Presentation {
  const label = { ok: "OK", info: "Info", warn: "Warning", fail: "Failed", pending: "Pending", skipped: "Skipped",
                  timeout: "Timed out" }[status];
  const color = { ok: "green", info: "blue", warn: "gold", fail: "red", timeout: "magenta" }[status] ?? "default";
  return { label: label ?? humanize(status), color, hint: "" };
}

/** A Health report's state in words. */
export function reportStatus(status: string): Presentation {
  switch (status) {
    case "queued": return { label: "Queued", color: "blue", hint: "" };
    case "running": return { label: "Running", color: "processing", hint: "" };
    case "completed": return { label: "Finished", color: "green", hint: "" };
    case "cancelled": return { label: "Cancelled", color: "default", hint: "" };
    case "interrupted": return { label: "Interrupted", color: "orange", hint: "The worker stopped. It was not rerun." };
    default: return { label: humanize(status), color: "default", hint: "" };
  }
}

const ACRONYMS = new Set(["api", "id", "ids", "url", "urls", "erp", "ci", "mcp", "sla", "pr", "prs", "csv", "pdf", "smtp", "ui"]);

/** A setting's name as a label: DESK_MAX_PAGES reads "Max pages" when most of
 *  the agent's settings start with DESK_. `prefix` is that shared first word. */
export function settingLabel(name: string, prefix?: string): string {
  const words = name.toLowerCase().split("_").filter(Boolean);
  if (prefix && words.length > 1 && words[0] === prefix) words.shift();
  const text = words.map((w) => (ACRONYMS.has(w) ? w.toUpperCase() : w)).join(" ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The first word most of these setting names share (DESK in DESK_MODE,
 *  DESK_CLOCK…), or undefined when no word starts at least half of them. */
export function settingPrefix(names: string[]): string | undefined {
  const counts = new Map<string, number>();
  for (const n of names) {
    const first = n.toLowerCase().split("_")[0];
    if (n.includes("_")) counts.set(first, (counts.get(first) ?? 0) + 1);
  }
  const [word, count] = [...counts].sort((a, b) => b[1] - a[1])[0] ?? [];
  return word && names.length > 1 && count * 2 >= names.length ? word : undefined;
}

/** A choice's value as a label: "sample" reads "Sample". */
export const optionLabel = (v: string | number) =>
  typeof v === "string" ? humanize(v).replace(/^./, (c) => c.toUpperCase()) : String(v);

export function runStatus(status: string): Presentation {
  const s = status.toUpperCase();
  if (s === "SUCCESS") return { label: "Succeeded", color: "green", hint: "" };
  if (s === "ERROR") return { label: "Failed", color: "red", hint: "" };
  if (s === "PENDING") return { label: "Running", color: "processing", hint: "" };
  if (s === "ENQUEUED") return { label: "Queued", color: "blue", hint: "" };
  if (s === "CANCELLED") return { label: "Cancelled", color: "default", hint: "" };
  if (s.includes("RETRIES") || s.includes("RECOVERY"))
    return { label: "Gave up", color: "red", hint: humanize(status.toLowerCase()) };
  return { label: humanize(status.toLowerCase()), color: "default", hint: "" };
}

// ---- activity sentences -------------------------------------------------------

export type Sentence = {
  /** Plain segments and highlighted entities, in reading order. */
  parts: { text: string; kind?: "person" | "capability" | "agent" | "actor" | "tool" }[];
  detail?: string;
  tone: "neutral" | "positive" | "negative";
  /** The row's label when "Allowed" / "Removed" doesn't fit (sign-in events). */
  tag?: string;
};

const text = (t: string) => ({ text: t });
const person = (t: string) => ({ text: t, kind: "person" as const });
const actor = (t: string) => ({ text: t, kind: "actor" as const });
const capability = (t: string) => ({ text: t, kind: "capability" as const });
const agent = (t: string) => ({ text: t, kind: "agent" as const });
const tool = (t: string) => ({ text: t, kind: "tool" as const });

export type ActivityContext = {
  agentName: (key: string) => string;
  catalog: (key: string) => Catalog | undefined;
  people: (subject: string) => string;
};

const inAgent = (hubName: string) => (hubName ? [text(" in "), agent(hubName)] : []);

const SIGN_IN_METHODS: Record<string, string> = {
  google: " with Google",
  microsoft: " with Microsoft",
  oidc: " with single sign-on",
  link: " with a one-time link",
};
/** How a sign-in happened, as a phrase ("" for a password). */
const signInMethod = (method?: string | null) => (method ? SIGN_IN_METHODS[method] ?? "" : "");

const providerName = (p?: string | null) => ({ google: "Google", microsoft: "Microsoft" } as Record<string, string>)[p ?? ""] ?? "single sign-on";

/** `md:<task>` is a markdown schedule task; anything else is a code workflow. */
function workflowLabel(name?: string | null) {
  if (!name) return "a workflow";
  return name.startsWith("md:") ? `the ${workflowTitle(name)} schedule` : `the ${workflowTitle(name)} workflow`;
}

const RUN_CONTROL_SURFACES: Record<string, string> = {
  owui: "from chat",
  web: "from chat",
  openwebui: "from chat",
  mcp: "over MCP",
  api: "over the API",
  whatsapp: "from WhatsApp",
  telegram: "from Telegram",
  cli: "from the CLI",
};

/** Where a run control came from, as the end of its sentence. Rows written
 *  before the surface was recorded have none, and read as before. */
function fromSurface(surface?: string | null) {
  if (!surface || surface === "system") return [];
  return [text(` ${RUN_CONTROL_SURFACES[surface] ?? `via ${humanize(surface)}`}`)];
}

/** A control-plane row (``hubzoid.control.audit``) keeps a short JSON summary
 *  in `permission`; anything else gives an empty one. */
function summaryOf(row: AuditRow): Record<string, unknown> {
  try {
    const v = JSON.parse(row.permission ?? "");
    return v && typeof v === "object" && !Array.isArray(v) ? v : {};
  } catch {
    return {};
  }
}

const isJsonSummary = (row: AuditRow) => (row.permission ?? "").trimStart().startsWith("{");

const DIAGNOSTIC_OUTCOMES: Record<string, string> = {
  completed: " finished",
  failed: " failed",
  cancelled: " were cancelled",
  interrupted: " were interrupted",
};

export function describeAccessChange(row: AuditRow, ctx: ActivityContext): Sentence {
  const who =
    row.actor === "owui-identity"
      ? "Account sync"
      : row.actor === "bootstrap"
        ? "Initial setup"
        : row.actor?.startsWith("cli:")
          ? `Server operator (${row.actor.slice(4)})`
          : row.actor
          ? ctx.people(row.actor)
          : "System";
  const subjectName = row.subject ? ctx.people(row.subject) : "";
  const hubName = row.hub && row.hub !== ORG ? ctx.agentName(row.hub) : "";
  const cap = row.permission
    ? capabilityLabel(row.permission, row.hub ? ctx.catalog(row.hub) : undefined)
    : "";
  const isOrgAdmin = row.hub === ORG && row.permission === MANAGE_ACCESS;
  switch (row.action) {
    case "grant":
      if (isOrgAdmin)
        return { tone: "positive", parts: [actor(who), text(" made "), person(subjectName), text(" an organization administrator")] };
      return {
        tone: "positive",
        parts: [actor(who), text(" allowed "), person(subjectName), text(" to "), capability(cap), text(" in "), agent(hubName)],
      };
    case "revoke":
      if (isOrgAdmin)
        return { tone: "negative", parts: [actor(who), text(" removed organization administrator rights from "), person(subjectName)] };
      if (row.permission === USE_HUB)
        return {
          tone: "negative",
          parts: [actor(who), text(" removed "), person(subjectName), text("’s access to "), agent(hubName)],
          detail: "Removing agent access also removes every capability in that agent.",
        };
      return {
        tone: "negative",
        parts: [actor(who), text(" removed "), capability(cap), text(" from "), person(subjectName), text(" in "), agent(hubName)],
      };
    case "revoke_all":
      return { tone: "negative", parts: [actor(who), text(" removed all access from "), person(subjectName)] };
    case "suspend":
      return { tone: "negative", parts: [actor(who), text(" blocked "), person(subjectName)] };
    case "reactivate":
      return { tone: "positive", parts: [actor(who), text(" reactivated "), person(subjectName)] };
    // Note: the store never writes action "bootstrap" — "bootstrap" is only ever
    // the actor. The first-admin event arrives as a "grant" of manage_access in
    // the org domain and renders through the isOrgAdmin branch above
    // ("Initial setup made … an organization administrator").
    case "activate":
      return {
        tone: "neutral",
        parts: hubName
          ? [text("Access for "), agent(hubName), text(" is now managed in this portal")]
          : [text("Access management was activated for this deployment")],
      };
    case "replace_hub_grants":
      return { tone: "neutral", parts: [actor(who), text(" replaced all access for "), agent(hubName), text(" (migration)")] };
    case "rollback":
      return { tone: "neutral", parts: [actor(who), text(" rolled back access for "), agent(hubName), text(" to a backup")] };
    case "restore_grant":
      return {
        tone: "neutral",
        parts: [actor(who), text(" restored "), capability(cap), text(" for "), person(subjectName), text(" in "), agent(hubName), text(" from a backup")],
      };
    case "account_replaced":
      return {
        tone: "negative",
        parts: [text("A new account reused "), person(subjectName), text("’s email")],
        detail: "Previous access was removed and the identity blocked until an administrator reviews it.",
      };
    // Run controls come from `hubzoid schedule run | pause | resume | cancel` on
    // the server, or from agent tools for people granted Run and control
    // workflows. The workflow (or, for a cancel, the run) is kept in the
    // permission column; a started run's id is the subject.
    case "run_start":
      return {
        tone: "neutral",
        parts: [actor(who), text(" started "), text(workflowLabel(row.permission)), ...inAgent(hubName), ...fromSurface(row.surface)],
        detail: row.subject ? `Run ${row.subject}` : undefined,
      };
    case "workflow_pause":
      return { tone: "negative", parts: [actor(who), text(" paused "), text(workflowLabel(row.permission)), text(" in "), agent(hubName), ...fromSurface(row.surface)] };
    case "workflow_resume":
      return { tone: "positive", parts: [actor(who), text(" resumed "), text(workflowLabel(row.permission)), text(" in "), agent(hubName), ...fromSurface(row.surface)] };
    case "run_cancel":
      return { tone: "negative", parts: [actor(who), text(" cancelled run "), text(row.permission || ""), text(" in "), agent(hubName), ...fromSurface(row.surface)] };
    case "account_unavailable":
      return {
        tone: "negative",
        parts: [person(subjectName), text("’s account is no longer available")],
        detail: "Access is paused until the account reappears in the chat app.",
      };
    // Account actions (the Console's account directory). The subject is the email.
    case "account_create":
      return { tone: "positive", parts: [actor(who), text(" added "), person(subjectName)] };
    case "account_create_failed":
      return {
        tone: "negative",
        parts: [actor(who), text(" couldn’t add "), person(subjectName)],
        detail: "No access was granted.",
      };
    case "account_approve":
      return { tone: "positive", parts: [actor(who), text(" approved "), person(subjectName), text("’s account")] };
    case "account_password_reset":
      return {
        tone: "neutral",
        parts: [actor(who), text(" reset the password for "), person(subjectName)],
        detail: "Their existing chat sessions were signed out.",
      };
    case "account_invitation_renewed":
      return {
        tone: "neutral",
        parts: [actor(who), text(" made a new sign-in link for "), person(subjectName)],
        detail: "They hadn’t signed in yet. The earlier link stopped working.",
      };
    case "account_role":
      // The new chat-app role is kept in the permission column.
      return {
        tone: "neutral",
        parts: [actor(who), text(" changed "), person(subjectName), text(` to ${row.permission === "admin" ? "Administrator" : "User"}`)],
      };
    case "account_delete":
      return {
        tone: "negative",
        parts: [actor(who), text(" deleted "), person(subjectName), text("’s account")],
        detail: "Their access was removed first.",
      };
    // A person's details. The subject is the email.
    case "account_name":
      return { tone: "neutral", parts: [actor(who), text(" changed the name of "), person(subjectName)] };
    case "phone_set":
      return { tone: "neutral", parts: [actor(who), text(" set the phone number of "), person(subjectName)] };
    case "phone_set_by_manager":
      return {
        tone: "neutral",
        parts: [actor(who), text(" set the phone number of "), person(subjectName)],
        detail: "It works only in agents they manage until an organization administrator confirms it.",
      };
    case "phone_confirmed":
      return {
        tone: "positive",
        parts: [actor(who), text(" confirmed the phone number of "), person(subjectName)],
        detail: "It now works in every agent they can use.",
      };
    case "phone_clear":
      return { tone: "negative", parts: [actor(who), text(" removed the phone number of "), person(subjectName)] };
    // Sign-in events of Hubzoid accounts. The subject is the account's email;
    // `permission` holds how they signed in (password, google, link, ...).
    case "signed_in":
      return {
        tone: "neutral",
        parts: [person(subjectName), text(" signed in"), text(signInMethod(row.permission))],
      };
    case "sign_in_failed":
      return {
        tone: "negative",
        tag: "Failed",
        parts: [text("A sign-in to "), person(subjectName), text("’s account failed")],
        detail: "Wrong password. Ten failures in 15 minutes lock sign-in for 15 minutes.",
      };
    // Two-step sign-in, devices and API keys. The subject is the account's
    // email; `permission` holds a key's first characters or a count.
    case "api_key_created":
      return {
        tone: "neutral", tag: "API key",
        parts: [person(subjectName), text(" made an API key"), ...(row.permission ? [text(` (${row.permission}…)`)] : [])],
      };
    case "api_key_revoked":
      return { tone: "negative", tag: "API key", parts: [person(subjectName), text(" revoked an API key")] };
    case "mfa_enabled":
      return { tone: "positive", tag: "Security", parts: [person(subjectName), text(" turned on two-step sign-in")] };
    case "mfa_disabled":
      return { tone: "negative", tag: "Security", parts: [person(subjectName), text(" turned off two-step sign-in")] };
    case "mfa_reset":
      return {
        tone: "neutral", tag: "Security",
        parts: [actor(who), text(" reset two-step sign-in for "), person(subjectName)],
        detail: "They set it up again at their next sign-in.",
      };
    case "mfa_recovery_code_used":
      return { tone: "neutral", tag: "Security", parts: [person(subjectName), text(" signed in with a recovery code")] };
    case "mfa_recovery_codes_replaced":
      return { tone: "neutral", tag: "Security", parts: [person(subjectName), text(" made new recovery codes")] };
    case "mfa_policy_changed":
      return {
        tone: "neutral", tag: "Security",
        parts: [actor(who), text(" set two-step sign-in to "),
          text(row.permission === "all" ? "required for everyone" : row.permission === "none" ? "optional" : "required for administrators")],
      };
    case "sign_in_method_changed":
      return {
        tone: "neutral", tag: "Security",
        parts: [actor(who), text(row.permission === "google" ? " moved everyone to Google sign-in" : " let people sign in each their own way")],
      };
    case "session_ended":
      return { tone: "neutral", tag: "Signed out", parts: [person(subjectName), text(" signed out a device")] };
    case "sessions_ended":
      return { tone: "neutral", tag: "Signed out", parts: [person(subjectName), text(" signed out their other devices")] };
    case "credentials_revoked":
      return {
        tone: "negative", tag: "Signed out",
        parts: row.actor === row.subject
          ? [person(subjectName), text(" signed out everywhere")]
          : [actor(who), text(" signed "), person(subjectName), text(" out everywhere")],
        detail: "Every session, API key and assistant connection of the account ended.",
      };
    case "sign_in_linked":
      return { tone: "neutral", tag: "Security", parts: [person(subjectName), text(" added a sign-in"), text(signInMethod(row.permission))] };
    case "sign_in_unlinked":
      return {
        tone: "negative", tag: "Security",
        parts: row.actor === row.subject
          ? [person(subjectName), text(` removed their ${providerName(row.permission)} sign-in`)]
          : [actor(who), text(" removed "), person(subjectName), text(`'s ${providerName(row.permission)} sign-in`)],
      };
    case "directory_saved":
      return { tone: "neutral", tag: "Company sign-in", parts: [actor(who), text(" saved company sign-in "), text(row.permission || "")] };
    case "directory_removed":
      return { tone: "negative", tag: "Company sign-in", parts: [actor(who), text(" removed company sign-in "), text(row.permission || "")] };
    case "scim_token_created":
      return { tone: "neutral", tag: "Company sign-in", parts: [actor(who), text(" made a SCIM token")] };
    case "scim_token_revoked":
      return { tone: "negative", tag: "Company sign-in", parts: [actor(who), text(" revoked a SCIM token")] };
    case "saml_tested":
      return { tone: "neutral", tag: "Company sign-in", parts: [actor(who), text(" tested company sign-in")] };
    case "signed_out":
      return { tone: "neutral", parts: [person(subjectName), text(" signed out")] };
    case "signed_up":
      return {
        tone: "neutral",
        parts: [person(subjectName), text(" signed up")],
        detail: "The account waits for an administrator’s approval.",
      };
    case "password_changed":
      return {
        tone: "neutral",
        parts: [person(subjectName), text(" changed their password")],
        detail: "Their other sessions were signed out.",
      };
    case "password_set_with_link":
      return {
        tone: "neutral",
        parts: [person(subjectName), text(" set a password with a one-time link")],
        detail: "Their other sessions were signed out.",
      };
    // Groups (the Groups screen). The group's name is kept in the permission column.
    case "group_create":
      return { tone: "positive", parts: [actor(who), text(" created the group "), person(row.permission || "")] };
    case "group_rename":
      return { tone: "neutral", parts: [actor(who), text(" renamed a group to "), person(row.permission || "")] };
    case "group_describe":
      return { tone: "neutral", parts: [actor(who), text(" changed the description of the group "), person(row.permission || "")] };
    case "group_delete":
      return {
        tone: "negative",
        parts: [actor(who), text(" deleted the group "), person(row.permission || "")],
        detail: "Its access and memberships were removed.",
      };
    case "group_member_add":
      return { tone: "positive", parts: [actor(who), text(" added "), person(subjectName), text(" to the group "), person(row.permission || "")] };
    case "group_member_remove":
      return { tone: "negative", parts: [actor(who), text(" removed "), person(subjectName), text(" from the group "), person(row.permission || "")] };
    // Changes proposed from chat, WhatsApp or MCP and confirmed in the Console.
    case "change_proposed":
      return {
        tone: "neutral",
        parts: [actor(who), text(" proposed a change for "), person(subjectName), ...inAgent(hubName)],
        detail: "Nothing changes until it is confirmed.",
      };
    case "change_confirmed":
      return { tone: "positive", parts: [actor(who), text(" confirmed a change for "), person(subjectName), ...inAgent(hubName)] };
    case "change_rejected":
      return { tone: "neutral", parts: [actor(who), text(" rejected a proposed change for "), person(subjectName), ...inAgent(hubName)] };
    case "change_expired":
      return {
        tone: "neutral",
        parts: [text("A proposed change for "), person(subjectName), ...inAgent(hubName), text(" expired")],
        detail: "It was not confirmed in time, so nothing changed.",
      };
    case "change_failed":
      return {
        tone: "negative",
        parts: [actor(who), text(" confirmed a change for "), person(subjectName), ...inAgent(hubName), text(", but it failed")],
        detail: "Nothing was applied.",
      };
    // Connector registry changes (Connectors). The capability id is in the permission column.
    case "connector_create":
    case "connector_update":
    case "connector_delete": {
      const id = capability((row.permission || "").replace(/^connector_/, ""));
      if (row.action === "connector_create")
        return { tone: "positive", parts: [actor(who), text(" added the connector "), id] };
      if (row.action === "connector_update")
        return { tone: "neutral", parts: [actor(who), text(" changed the connector "), id] };
      return {
        tone: "negative",
        parts: [actor(who), text(" removed the connector "), id],
        detail: "Everyone’s connection to it was removed.",
      };
    }
    // Health checks and support bundles (Organization → Health). The subject
    // is the report's or bundle's id, kept in the event's details.
    case "diagnostic.requested": {
      const checks = Number(summaryOf(row).checks) || 0;
      return {
        tone: "neutral", tag: "Health",
        parts: [actor(who), text(" ran health checks"), ...(hubName ? [text(" for "), agent(hubName)] : [text(" for the whole deployment")])],
        detail: checks ? `${checks} ${checks === 1 ? "check" : "checks"}.` : undefined,
      };
    }
    case "diagnostic.completed": {
      const status = String(summaryOf(row).status ?? "");
      return {
        tone: status === "completed" ? "neutral" : "negative", tag: "Health",
        parts: [text("Health checks"), ...(hubName ? [text(" for "), agent(hubName)] : []), text(DIAGNOSTIC_OUTCOMES[status] ?? " ended")],
      };
    }
    case "bundle.created":
      return { tone: "neutral", tag: "Health", parts: [actor(who), text(" made a support bundle")] };
    case "bundle.downloaded":
      return { tone: "neutral", tag: "Health", parts: [actor(who), text(" downloaded a support bundle")] };
    case "bundle.link_renewed":
      return { tone: "neutral", tag: "Health", parts: [actor(who), text(" renewed a support bundle’s download link")] };
    case "bundle.deleted":
      return { tone: "negative", tag: "Health", parts: [actor(who), text(" deleted a support bundle")] };
    // Cards (mcp-apps.yaml).
    case "apps.apply":
      return { tone: "neutral", tag: "Cards", parts: [actor(who), text(" changed the card settings"), ...inAgent(hubName)] };
    case "apps.revoke": {
      const reason = summaryOf(row).reason;
      return {
        tone: "negative", tag: "Cards",
        parts: [actor(who), text(" removed a card"), ...inAgent(hubName)],
        detail: typeof reason === "string" && reason ? reason : undefined,
      };
    }
    // The parity ledger (Settings → Advanced).
    case "parity_candidate.created":
      return { tone: "neutral", tag: "Parity ledger", parts: [actor(who), text(" made a parity ledger candidate")] };
    case "parity.reviewed": {
      const decision = summaryOf(row).decision;
      return {
        tone: "neutral", tag: "Parity ledger",
        parts: [actor(who), text(" reviewed a parity ledger candidate")],
        detail: typeof decision === "string" && decision ? `Decision: ${humanize(decision)}.` : undefined,
      };
    }
    case "parity.frozen":
      return { tone: "neutral", tag: "Parity ledger", parts: [actor(who), text(" froze a parity ledger candidate")] };
    // Who can open a shared page: the record holds "<page id>:<audience>"; the id stays in the details.
    case "artifact_audience":
    case "artifact.audience": {
      const aud = (row.permission || "").split(":").pop();
      const to = { hub: "everyone who uses the agent", people: "named people", domain: "everyone at the company", link: "anyone with the link", owner: "only its owner" }[aud ?? ""];
      return { tone: "neutral", parts: [actor(who), text(" changed who can open a shared page"), ...(to ? [text(` to ${to}`)] : []), ...inAgent(hubName)] };
    }
    // An action with no sentence of its own reads as its words. Ids and JSON
    // summaries are not words: they stay in the event's details.
    default: {
      const named = row.subject && (row.subject.includes("@") || row.subject === EVERYONE || isService(row.subject)) ? subjectName : "";
      return {
        tone: "neutral",
        parts: [
          actor(who),
          text(` ${humanize((row.action || "changed").replaceAll(".", " "))}`),
          ...(named ? [text(" "), person(named)] : []),
          ...(cap && !isJsonSummary(row) ? [text(" "), capability(cap)] : []),
          ...inAgent(hubName),
        ],
      };
    }
  }
}

export function explainDecisionReason(reason: string | undefined) {
  switch (reason) {
    case "grant":
    case "group":
      return "";
    case "unrestricted":
      return "This tool does not require a permission.";
    case "no-grant":
      return "They do not have the permission this tool requires.";
    case "no-group":
      return "They were not in the group the tool required (before access was managed in Settings).";
    case "anonymous":
      return "The caller was not signed in.";
    case "blocked":
      return "Their account is blocked.";
    case "store-error":
      return "The access store was unavailable, so the request was refused.";
    default:
      if (reason?.startsWith("surface:"))
        return `Restricted tools are not allowed from ${humanize(reason.slice(8))}.`;
      return reason ? humanize(reason) : "";
  }
}

export function describeDecision(row: AuditRow, ctx: ActivityContext): Sentence {
  const who = row.user && row.user !== "anonymous" ? ctx.people(row.user) : "Someone not signed in";
  const hubName = row.hub ? ctx.agentName(row.hub) : "";
  const toolName = row.tool || "a tool";
  const surface = row.surface && row.surface !== "system" ? ` via ${humanize(row.surface)}` : "";
  const detail = explainDecisionReason(row.reason);
  if (row.decision === "deny")
    return {
      tone: "negative",
      parts: [person(who), text(" was denied "), tool(toolName), text(" in "), agent(hubName), text(surface)],
      detail,
    };
  return {
    tone: "positive",
    parts: [person(who), text(" used "), tool(toolName), text(" in "), agent(hubName), text(surface)],
    detail,
  };
}

/** A tool call from the audit log (every tool, not only restricted ones). */
export function describeToolCall(row: AuditRow, ctx: ActivityContext): Sentence {
  const who = row.user && row.user !== "anonymous" ? ctx.people(row.user) : "Someone not signed in";
  const hubName = row.hub ? ctx.agentName(row.hub) : "";
  const toolName = row.tool || "a tool";
  const surface = row.surface && row.surface !== "system" ? ` via ${humanize(row.surface)}` : "";
  const from = row.server ? ` from ${row.server.replace(/^connector:/, "")}` : "";
  if (row.decision === "deny")
    return {
      tone: "negative",
      tag: "Denied",
      parts: [person(who), text(" was refused "), tool(toolName), text(from), ...inAgent(hubName), text(surface)],
      detail: explainDecisionReason(row.reason),
    };
  const took = typeof row.duration_ms === "number" ? ` in ${formatDuration(row.duration_ms)}` : "";
  if (row.outcome === "error")
    return {
      tone: "negative",
      tag: "Error",
      parts: [person(who), text("’s call to "), tool(toolName), text(from), text(" failed"), ...inAgent(hubName),
              text(surface)],
      detail: row.error ? `It ended with ${row.error}${took}.` : undefined,
    };
  return {
    tone: "positive",
    tag: "Ran",
    parts: [person(who), text(" used "), tool(toolName), text(from), ...inAgent(hubName), text(surface)],
    detail: took ? `It finished${took}.` : undefined,
  };
}

const AUTH_EVENTS: Record<string, { tag: string; phrase: string; tone: Sentence["tone"] }> = {
  "auth.attempt_failed": { tag: "Failed", phrase: " failed a sign-in step", tone: "negative" },
  "auth.sign_in_failed": { tag: "Failed", phrase: " entered a wrong password", tone: "negative" },
  "auth.locked_out": { tag: "Locked", phrase: " was locked out after too many tries", tone: "negative" },
  "auth.api_key_used": { tag: "Key", phrase: " used a personal API key", tone: "neutral" },
};

/** A sign-in event from the audit log (failures, lockouts, API key use). */
export function describeAuthEvent(row: AuditRow, ctx: ActivityContext): Sentence {
  const known = AUTH_EVENTS[row.event ?? ""] ?? { tag: "Sign-in", phrase: ` ${humanize(row.event ?? "event")}`,
                                                  tone: "neutral" as const };
  const who = row.user || row.actor ? ctx.people((row.user || row.actor) as string) : "Someone";
  const from = row.client ? ` from ${row.client}` : "";
  return { tone: known.tone, tag: known.tag, parts: [person(who), text(known.phrase + from)] };
}

/** Keep unfamiliar cron expressions exact rather than inventing a schedule. */
export function describeCron(cron: string): string {
  const p = cron.trim().split(/\s+/);
  if (p.length !== 5) return "Custom schedule";
  const [minute, hour, day, month, weekday] = p;
  if (day !== "*" || month !== "*") return "Custom schedule";
  if (hour === "*" && weekday === "*" && minute === "*") return "Every minute";
  if (hour === "*" && weekday === "*" && /^\*\/\d+$/.test(minute)) return `Every ${minute.slice(2)} minutes`;
  if (/^\d+$/.test(minute) && /^\d+$/.test(hour)) {
    const time = `${hour.padStart(2, "0")}:${minute.padStart(2, "0")}`;
    if (weekday === "*") return `Daily at ${time}`;
    if (weekday === "1-5") return `Weekdays at ${time}`;
    if (/^[0-7]$/.test(weekday)) return `Every ${["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"][Number(weekday) % 7]} at ${time}`;
  }
  return "Custom schedule";
}

export function prettyOutput(value?: string | null): string {
  if (!value) return "";
  try { return JSON.stringify(JSON.parse(value), null, 2); } catch { return value; }
}

export const short = (n: number) => new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(n);
