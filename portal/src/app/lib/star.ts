// The quiet "Star on GitHub" invitation (Settings foot and the account menu),
// for people who manage the deployment. What each person did with it is kept
// in this browser only: nothing goes to a server and nothing calls GitHub.
//
//  - The first X hides it for a week. The second X hides it for good.
//  - It warms once (the row turns the accent colour and back): the first
//    time Settings shows it after this browser has seen a complete answer
//    from an agent (a first useful result).
//  - A click on the link counts as done: no glow after it, and the account
//    menu stops offering it. The Settings link stays, since we can't tell
//    whether they starred.
//  - `hidden_features: [github_star]` in the brand turns all of it off.
import { useSyncExternalStore } from "react";

export const REPO = "https://github.com/hubzoid/hubzoid";
export const HIDE_FOR_NOW_DAYS = 7;
const DAY = 86_400_000;
/** The old per-browser "hidden for good" flag (2.1.x). */
export const LEGACY_KEY = "hz.settings.hideStar";
/** Set once this browser has seen a complete answer. */
export const ANSWERED_KEY = "hz.star.answered";
export const stateKey = (userId: string | undefined) => `hz.star.${userId || "local"}`;

export type StarState = {
  /** Times X was pressed: 1 hides it until `hideUntil`, 2 for good. */
  dismissals: number;
  hideUntil: number;
  clicked: boolean;
  glowed: boolean;
};

const EMPTY: StarState = { dismissals: 0, hideUntil: 0, clicked: false, glowed: false };

/** The saved state, or the start for someone new. Someone who hid the star
 *  before re-showing existed counts as one press of X, made `now`. */
export function parseState(raw: string | null, legacy: string | null, now: number): StarState {
  if (raw) {
    try {
      const v = JSON.parse(raw) as Partial<StarState>;
      return {
        dismissals: Number.isFinite(v.dismissals) ? Math.max(0, Number(v.dismissals)) : 0,
        hideUntil: Number.isFinite(v.hideUntil) ? Number(v.hideUntil) : 0,
        clicked: v.clicked === true,
        glowed: v.glowed === true,
      };
    } catch {
      /* unreadable: start over */
    }
  }
  if (legacy === "1") return { ...EMPTY, dismissals: 1, hideUntil: now + HIDE_FOR_NOW_DAYS * DAY };
  return { ...EMPTY };
}

/** The brand allows it and this person manages the deployment (the server
 *  sends the version only to them). */
export function starAllowed(version: string | undefined, hiddenFeatures: readonly string[] | undefined): boolean {
  return Boolean(version) && !(hiddenFeatures ?? []).includes("github_star");
}

export const isVisible = (s: StarState, now: number) => s.dismissals < 2 && now >= s.hideUntil;
export const inMenu = (s: StarState, now: number) => isVisible(s, now) && !s.clicked;
export const shouldGlow = (s: StarState, answered: boolean, now: number) =>
  answered && isVisible(s, now) && !s.clicked && !s.glowed;

export function dismissed(s: StarState, now: number): StarState {
  const dismissals = s.dismissals + 1;
  return { ...s, dismissals, hideUntil: dismissals >= 2 ? 0 : now + HIDE_FOR_NOW_DAYS * DAY };
}

/** Whether a finished reply holds some answer text (not only tools,
 *  reasoning or empty parts). */
export function hasAnswerText(content: unknown): boolean {
  if (typeof content === "string") return content.trim().length > 0;
  if (!Array.isArray(content)) return false;
  return content.some(
    (p) => p && typeof p === "object" && (p as { type?: unknown }).type === "text" && String((p as { text?: unknown }).text ?? "").trim().length > 0,
  );
}

// Storage. Other tabs' changes arrive as storage events. A key the browser
// refused to save is kept in memory for this visit.
const memory = new Map<string, string>();
const listeners = new Set<() => void>();
let tick = 0;

function read(key: string): string | null {
  if (memory.has(key)) return memory.get(key) ?? null;
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function store(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
    memory.delete(key);
  } catch {
    memory.set(key, value);
  }
}

function notify() {
  tick += 1;
  for (const l of listeners) l();
}

function write(key: string, value: string) {
  store(key, value);
  notify();
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (e) => {
    if (e.key === null || e.key.startsWith("hz.star.") || e.key === LEGACY_KEY) notify();
  });
}

function subscribe(l: () => void) {
  listeners.add(l);
  return () => listeners.delete(l);
}

export function loadState(userId: string | undefined, now = Date.now()): StarState {
  const raw = read(stateKey(userId));
  const s = parseState(raw, read(LEGACY_KEY), now);
  // Save a carried-over old flag at once, so its week starts only once. No
  // notify: this runs while rendering, and nothing visible changes.
  if (!raw && s.dismissals) store(stateKey(userId), JSON.stringify(s));
  return s;
}

function save(userId: string | undefined, s: StarState) {
  write(stateKey(userId), JSON.stringify(s));
}

/** Called when an agent's answer completes, so the next Settings visit can glow. */
export function markAnswered() {
  if (read(ANSWERED_KEY) !== "1") write(ANSWERED_KEY, "1");
}

/** The star for this person, kept in step across the places that show it. */
export function useStar(userId: string | undefined) {
  useSyncExternalStore(subscribe, () => tick, () => tick);
  const now = Date.now();
  const state = loadState(userId, now);
  return {
    state,
    visible: isVisible(state, now),
    inMenu: inMenu(state, now),
    shouldGlow: shouldGlow(state, read(ANSWERED_KEY) === "1", now),
    /** Whether the next X hides it for good. */
    finalDismiss: state.dismissals >= 1,
    dismiss: () => save(userId, dismissed(loadState(userId), Date.now())),
    markClicked: () => save(userId, { ...loadState(userId), clicked: true }),
    markGlowed: () => save(userId, { ...loadState(userId), glowed: true }),
  };
}
