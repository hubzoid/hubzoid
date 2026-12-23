// People's full names, for the pages that say who did something. Learnings,
// runs and reads name a person by address; the agent answers with the name the
// organization knows ("Ana Smith"). Until it answers, or when it doesn't know
// one, the address reads as a name ("ana.smith@x" gives "Ana Smith").
import { createContext, useContext, useEffect, useSyncExternalStore } from "react";
import { get, hubUrl } from "./api";

/** The agent to ask, for `By` and anything else under it. */
export const NamesBase = createContext<string | undefined>(undefined);

const known = new Map<string, string>();
const asked = new Set<string>();
const queue = new Map<string, Set<string>>();
const subs = new Set<() => void>();
let version = 0;
let timer: ReturnType<typeof setTimeout> | null = null;

const key = (who: string) => who.trim().toLowerCase();

function flush() {
  timer = null;
  for (const [base, set] of queue) {
    queue.delete(base);
    const who = [...set];
    for (let i = 0; i < who.length; i += 50) {
      const part = who.slice(i, i + 50);
      get<{ names?: Record<string, string> }>(hubUrl(base, `/api/learnings/people?who=${encodeURIComponent(part.join(","))}`)).then(
        (r) => {
          let changed = false;
          for (const [k, v] of Object.entries(r.names ?? {})) {
            if (v && known.get(k) !== v) (known.set(k, v), (changed = true));
          }
          if (changed) {
            version++;
            subs.forEach((f) => f());
          }
        },
        // A failed lookup may be asked again (next render that needs it), not left as a guess for good.
        () => part.forEach((k) => asked.delete(`${base}|${k}`)),
      );
    }
  }
}

function ask(base: string, emails: Iterable<string | null | undefined>) {
  for (const e of emails) {
    if (!e || !e.includes("@")) continue;
    const k = key(e);
    if (asked.has(`${base}|${k}`)) continue;
    asked.add(`${base}|${k}`);
    if (!queue.has(base)) queue.set(base, new Set());
    queue.get(base)!.add(k);
  }
  if (queue.size && !timer) timer = setTimeout(flush, 0);
}

/** "ana.smith@example.org" reads as "Ana Smith"; a name stays a name. */
export function nameFromAddress(who: string | null | undefined): string {
  const value = (who ?? "").trim();
  if (!value) return "";
  const at = value.indexOf("@");
  if (at <= 0) return value;
  return value
    .slice(0, at)
    .split(/[._+-]+/)
    .filter(Boolean)
    .map((w) => w[0].toUpperCase() + w.slice(1))
    .join(" ");
}

/** A function that names a person by their address, with their full name once known. */
export function useNames(base: string | undefined, emails: (string | null | undefined)[] = []): (who: string | null | undefined) => string {
  const fromContext = useContext(NamesBase);
  const at = base ?? fromContext;
  const list = emails.filter(Boolean).join(",");
  useEffect(() => {
    if (at !== undefined && list) ask(at, list.split(","));
  }, [at, list]);
  useSyncExternalStore(
    (f) => (subs.add(f), () => void subs.delete(f)),
    () => version,
  );
  return (who) => (who ? known.get(key(who)) ?? nameFromAddress(who) : "");
}
