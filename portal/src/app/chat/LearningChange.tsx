// One learning as a reviewer reads it: one sentence, then the change as Git
// shows it, in the file it is in. The server works out the lines (service.changes).
// A decision carries the revision and digest the page showed, so an approval
// is always for the exact text on screen.
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { FileText } from "lucide-react";
import { ApiError, enc, get, hubUrl, post } from "../lib/api";
import { t } from "../i18n/en";
import { Button, cx } from "../components/ui";
import { when, type ChangeRow, type Changes, type Learning, shownStatus } from "../lib/learning";
import { nameFromAddress } from "../lib/people";

const L = t.learning;

export const errText = (e: unknown, fallback: string) => (e instanceof ApiError && e.hasServerMessage ? e.message : fallback);

export function useLearning(base: string, id: number) {
  const url = hubUrl(base, `/api/learnings/${enc(String(id))}`);
  const [item, setItem] = useState<Learning | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    try {
      setItem(await get<Learning>(url));
      setError(null);
    } catch (e) {
      setError(errText(e, L.loadFailed));
    }
  }, [url]);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (item && item.status !== "pending" && item.files !== "waiting") return;
    const timer = window.setInterval(() => void load(), 5000);
    return () => window.clearInterval(timer);
  }, [item, load]);
  return { item, setItem, error, load, url };
}

/** "Waiting for review", or "In use · approved by Ravi, 5 Dec". The files state only when it is a problem. */
export function learningStatus(c: Learning, nameOf: (who: string) => string = nameFromAddress): string {
  // An approved stop reads "Stopped". An approved edit is a decision, not a learning in use.
  const word = c.change === "edit" && c.status === "approved" ? L.editMade : L.status[shownStatus(c)] ?? c.status;
  const verb = L.decidedVerb[c.status];
  const decided = c.decided_by && c.status !== "pending" && verb ? L.decidedBy(word, `${verb} by ${nameOf(c.decided_by)}`, when(c.decided_at)) : word;
  const files = c.files === "blocked" || c.files === "needs_review" ? ` · ${L.files[c.files]}` : "";
  return `${decided}${files}`;
}

/** "knowledge/delivery-times.md" reads as "Delivery times". */
export function fileName(path: string): string {
  const base = (path.split("/").pop() || path).replace(/\.md$/i, "");
  if (base.toUpperCase() === "AGENTS") return "Instructions";
  if (base.toUpperCase() === "SKILL") return fileName(path.split("/").slice(0, -1).join("/") || base);
  const words = base.replace(/[-_]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The words that changed between two short passages, so "4,000" and "5,000" stand out. */
type Mark = [string, string, string];
function wordDiff(a: string, b: string): { a: Mark; b: Mark } | null {
  const A = a.split(/(\s+)/);
  const B = b.split(/(\s+)/);
  let pre = 0;
  while (pre < A.length && pre < B.length && A[pre] === B[pre]) pre++;
  let suf = 0;
  while (suf < A.length - pre && suf < B.length - pre && A[A.length - 1 - suf] === B[B.length - 1 - suf]) suf++;
  if (pre === 0 && suf === 0) return null;
  const part = (X: string[]): Mark => [X.slice(0, pre).join(""), X.slice(pre, X.length - suf).join(""), X.slice(X.length - suf).join("")];
  return { a: part(A), b: part(B) };
}

const SIGNS = { "+": "is-add", "-": "is-del", " ": "is-same", "@": "is-gap" } as const;

/** Each removed line next to the added line that replaces it, with the words that differ. */
function marksOf(rows: ChangeRow[]): Map<number, Mark> {
  const out = new Map<number, Mark>();
  for (let i = 0; i < rows.length; ) {
    let d = i;
    while (rows[d]?.sign === "-") d++;
    let a = d;
    while (rows[a]?.sign === "+") a++;
    if (d - i > 0 && d - i === a - d) {
      for (let k = 0; k < d - i; k++) {
        const m = wordDiff(rows[i + k].text, rows[d + k].text);
        if (m) out.set(i + k, m.a).set(d + k, m.b);
      }
    }
    i = Math.max(a, i + 1);
  }
  return out;
}

/** The lines themselves: a minus on red for what goes, a plus on green for
 *  what comes, and the lines around it, with the file's line numbers. */
export function ChangeRows({ rows, limit, numbers = true }: { rows: ChangeRow[]; limit?: number; numbers?: boolean }) {
  const [open, setOpen] = useState(false);
  const marks = marksOf(rows);
  const cut = !!limit && rows.length > limit + 1 && !open;
  return (
    <>
      <ol className={cx("hz-cdiff-rows", !numbers && "is-plain")}>
        {(cut ? rows.slice(0, limit) : rows).map((r, i) => {
          const m = marks.get(i);
          return (
            <li key={i} className={SIGNS[r.sign]} data-sign={r.sign}>
              {numbers && <span className="hz-cdiff-n" aria-hidden>{r.line ?? ""}</span>}
              <span className="hz-cdiff-s" aria-hidden>{r.sign === "-" ? "−" : r.sign === "+" ? "+" : ""}</span>
              <span className="hz-cdiff-t">
                {r.sign === "-" || r.sign === "+" ? <span className="sr-only">{r.sign === "-" ? L.removedLine : L.addedLine}</span> : null}
                {r.sign === "@" ? "…" : m && m[1].trim() ? <>{m[0]}<mark>{m[1]}</mark>{m[2]}</> : r.text || " "}
              </span>
            </li>
          );
        })}
      </ol>
      {!!limit && rows.length > limit + 1 && (
        <button type="button" className="hz-link-btn !px-3 !py-2" onClick={() => setOpen(!open)} data-testid="learning-change-more">
          {open ? L.showLess : L.showAll(rows.length)}
        </button>
      )}
    </>
  );
}

const fileKind = (path: string) => (/(^|\/)AGENTS\.md$/i.test(path) ? L.fileKind.instructions : /(^|\/)skills\//i.test(path) ? L.fileKind.skill : L.fileKind.note);

/** One change as Git shows it: the file, how many lines come and go, then the lines. */
export function ChangeDiff({ changes, limit, foot }: { changes: Changes; limit?: number; foot?: string }) {
  const { path, rows, added, removed, file } = changes;
  return (
    <div className="hz-cdiff" data-testid="learning-change" data-file={file}>
      <div className="hz-cdiff-head">
        <FileText size={14} aria-hidden className="flex-none text-mute" />
        <span className="hz-cdiff-path" data-testid="learning-change-path">{path}</span>
        <span className={cx("hz-cdiff-kind", file === "new" && "is-add", file === "removed" && "is-del")}>
          {file === "new" ? L.fileNew : file === "removed" ? L.fileGone : fileKind(path)}
        </span>
        <span className="hz-cdiff-counts" aria-label={L.counts(added, removed)}>
          {added > 0 && <span className="is-add">+{added}</span>}
          {removed > 0 && <span className="is-del">−{removed}</span>}
        </span>
      </div>
      {rows.length > 0 ? <ChangeRows rows={rows} limit={limit} /> : <p className="hz-cdiff-foot">{changes.fits ? L.noChange : L.noFit}</p>}
      {file === "removed" && <p className="hz-cdiff-foot">{L.fileGoneNote}</p>}
      {file !== "removed" && rows.length > 0 && (foot || !changes.on_disk) && <p className="hz-cdiff-foot" data-testid="learning-saved">{foot || L.fileKept}</p>}
    </div>
  );
}

/** What the change does, in one sentence. The lines below it show the same. */
function changeCaption(c: Learning, x: Changes): string {
  if (c.status === "retired" && !c.change) return L.stoppedDid;
  if (c.status !== "pending") return L.did[c.status === "approved" || c.status === "retired" ? c.change ?? "new" : "no"];
  if (c.change === "retire") return x.added > 0 ? L.would.undo : L.would.retire;
  if (!x.added && x.removed) return L.would.retire;
  return x.removed > 0 ? L.would.edit : L.would.new;
}

/** The change a learning makes, worked out by the server from the text the agent reads now. */
export function ChangeView({ base, item, compact = false }: { base: string; item: Learning; compact?: boolean }) {
  const [full, setFull] = useState<Learning | null>(item.changes ? item : null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (item.changes) return setFull(item);
    let live = true;
    get<Learning>(hubUrl(base, `/api/learnings/${item.id}`)).then((x) => live && (setFull(x), setError(null)), (e) => live && setError(errText(e, L.loadFailed)));
    return () => {
      live = false;
    };
  }, [base, item]);
  if (!full?.changes) return <p className="m-0 text-[13px] text-mute">{error ?? L.loading}</p>;
  return (
    <div className={cx("hz-change", full.status === "retired" && !full.change && "is-past")}>
      {full.changes.rows.length > 0 && <p className="hz-change-head m-0" data-testid="learning-summary">{changeCaption(full, full.changes)}</p>}
      <ChangeDiff changes={full.changes} limit={compact ? 8 : 40} foot={full.status === "approved" && full.files && (full.files !== "kept" || full.changes.on_disk) ? L.savedWhere[full.files] : undefined} />
    </div>
  );
}

/** Approve or reject exactly the text on screen. */
export function useLearningDecision(item: Learning, url: string, onDone: (c: Learning) => void, onStale?: () => void) {
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const decide = async (decision: "approve" | "reject", note?: string) => {
    setBusy(decision);
    setFailure(null);
    try {
      onDone(await post<Learning>(`${url}/decision`, { decision, revision: item.revision, digest: item.digest, note: note || undefined }));
    } catch (e) {
      // The text changed since it was shown: show the latest, never decide on it blind.
      if (e instanceof ApiError && e.status === 409 && /changed|digest|revision|binding/i.test(`${e.code} ${e.message}`)) {
        setFailure(L.changed);
        onStale?.();
      } else setFailure(errText(e, L.unknownOutcome));
    } finally {
      setBusy(null);
    }
  };
  return { busy, failure, decide };
}

/** The optional reason, then Reject. The same in To review and on a learning's page. */
export function RejectForm({ decision, onCancel }: { decision: ReturnType<typeof useLearningDecision>; onCancel: () => void }) {
  const [note, setNote] = useState("");
  return (
    <form className="hz-decide" onSubmit={(e) => (e.preventDefault(), void decision.decide("reject", note))}>
      <input className="hz-input !max-w-none text-[13px]" placeholder={L.note} value={note} onChange={(e) => setNote(e.target.value)} aria-label={L.note} data-testid="learning-note" autoFocus />
      <div className="hz-decide-bar justify-end">
        <Button size="sm" variant="ghost" disabled={!!decision.busy} onClick={onCancel}>
          {t.memory.cancel}
        </Button>
        <Button size="sm" type="submit" variant="danger" loading={decision.busy === "reject"} disabled={!!decision.busy} data-testid="learning-reject-confirm">
          {L.reject}
        </Button>
      </div>
    </form>
  );
}

/** The bar under a change: what else can be done on the left (`more`), the decision on the right. */
export function LearningDecide({ item, url, onDone, onStale, more }: { item: Learning; url: string; onDone: (c: Learning) => void; onStale?: () => void; more?: ReactNode }) {
  const decision = useLearningDecision(item, url, onDone, onStale);
  const { busy, failure, decide } = decision;
  const [rejecting, setRejecting] = useState(false);
  return (
    <div className="hz-decide" data-testid="learning-decide">
      {rejecting ? (
        <RejectForm decision={decision} onCancel={() => setRejecting(false)} />
      ) : (
        <div className="hz-decide-bar">
          {more}
          <span className="flex-1" />
          <Button size="sm" disabled={!!busy} onClick={() => setRejecting(true)} data-testid="learning-reject">
            {L.reject}
          </Button>
          <Button size="sm" variant="primary" loading={busy === "approve"} disabled={!!busy} onClick={() => void decide("approve")} data-testid="learning-approve">
            {L.approve}
          </Button>
        </div>
      )}
      {failure && (
        <p className="m-0 text-[12.5px] text-danger" role="alert" data-testid="learning-decide-error">
          {failure}
        </p>
      )}
    </div>
  );
}

/** Withdraw your own waiting suggestion, or undo one you added a moment ago. */
export function useLearningUndo(item: Learning | null, url: string, onDone: (c: Learning) => void) {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const run = async () => {
    if (!item) return;
    setBusy(true);
    setFailure(null);
    try {
      const c = await post<Learning>(`${url}/change`, { action: item.status === "pending" ? "withdraw" : "reverse", undo: true });
      // Undoing an added learning answers with the retire it made: show the original, now no longer used.
      onDone(c.id === item.id ? c : await get<Learning>(url));
    } catch (e) {
      setFailure(errText(e, L.unknownOutcome));
    } finally {
      setBusy(false);
    }
  };
  return { busy, failure, run };
}
