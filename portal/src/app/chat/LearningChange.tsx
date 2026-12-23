// One learning as a reviewer reads it: a summary line, then the text as it is
// now and as it will be, in plain words. No diff headers, no inner scroll box.
// A decision carries the revision and digest the page showed, so an approval
// is always for the exact text on screen.
import { useCallback, useEffect, useState } from "react";
import { ApiError, enc, get, hubUrl, post } from "../lib/api";
import { t } from "../i18n/en";
import { Button, cx } from "../components/ui";
import { DiffView } from "./HubChangeCard";
import { MarkdownBlock } from "./Markdown";
import { shortName, when, type Learning, shownStatus } from "../lib/learning";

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
export function learningStatus(c: Learning, nameOf: (who: string) => string = shortName): string {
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

const lines = (s: string | null | undefined) => (s ?? "").replace(/\s+$/, "").split("\n");
const count = (s: string | null | undefined) => (s && s.trim() ? lines(s).length : 0);

/** A new note: the file did not exist before this learning. */
const isNewNote = (item: Learning) => item.kind === "add" && !!item.diff && /^@@ -0,0 /m.test(item.diff);

export function changeSummary(item: Learning): string {
  const name = fileName(item.path);
  if (item.kind === "remove") return L.summary.remove(count(item.find_text), name);
  if (item.kind === "correct") return L.summary.correct(count(item.find_text), count(item.new_text), name);
  if (isNewNote(item)) return L.summary.create(item.title || name);
  return L.summary.add(count(item.new_text), name);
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

function Passage({ label, text, tone, limit, mark, testid }: { label: string; text: string; tone: "now" | "after"; limit: number | null; mark?: Mark; testid: string }) {
  const all = lines(text);
  const [open, setOpen] = useState(false);
  const cut = limit !== null && all.length > limit + 1 && !open;
  const shown = cut ? all.slice(0, limit!).join("\n") : all.join("\n");
  return (
    <div className={cx("hz-change-part", tone === "now" ? "is-now" : "is-after")} data-testid={testid}>
      <div className="hz-change-label">{label}</div>
      {mark && mark[1].trim() ? (
        <p className="hz-change-text">
          {mark[0]}
          <mark className="hz-change-mark">{mark[1]}</mark>
          {mark[2]}
        </p>
      ) : (
        <MarkdownBlock text={shown} className="hz-change-text" />
      )}
      {limit !== null && all.length > limit + 1 && (
        <button type="button" className="hz-link-btn" onClick={() => setOpen(!open)} data-testid={`${testid}-more`}>
          {open ? L.showLess : L.showAll(all.length)}
        </button>
      )}
    </div>
  );
}

/** The change in words: summary line, Now and After, and the file one tap away. */
export function ChangeView({ base, item, compact = false }: { base: string; item: Learning; compact?: boolean }) {
  const [full, setFull] = useState<Learning | null>(item.diff !== undefined || item.kind === "remove" || item.new_text !== undefined ? item : null);
  const [inFile, setInFile] = useState(false);
  useEffect(() => {
    if (item.diff !== undefined) return setFull(item);
    let live = true;
    get<Learning>(hubUrl(base, `/api/learnings/${item.id}`)).then((x) => live && setFull(x), () => live && setFull(item));
    return () => {
      live = false;
    };
  }, [base, item]);
  const c = full ?? item;
  const before = c.kind === "add" ? "" : c.find_text ?? "";
  const after = c.kind === "remove" ? "" : c.new_text ?? "";
  const small = count(before) <= 2 && count(after) <= 2 && !!before && !!after;
  const words = small ? wordDiff(before, after) : null;
  const beforeLimit = 6;
  const afterLimit = compact ? 6 : null;
  const diff = (c.diff ?? "")
    .split("\n")
    .filter((l) => !l.startsWith("---") && !l.startsWith("+++") && !l.startsWith("@@"))
    .join("\n");
  return (
    <div className="hz-change" data-testid="learning-change">
      <div className="hz-change-head">
        <span className="text-ink" title={c.path} data-testid="learning-summary">
          {changeSummary(c)}
        </span>
      </div>
      {before && (
        <Passage label={c.kind === "remove" ? L.removes : c.status === "pending" ? L.now : L.before} text={before} tone="now" limit={beforeLimit} mark={words?.a} testid="learning-before" />
      )}
      {after && (
        <Passage label={c.kind === "correct" ? L.after : L.adds} text={after} tone="after" limit={afterLimit} mark={words?.b} testid="learning-after" />
      )}
      {diff.trim() && (
        <div className="hz-change-foot">
          <button type="button" className="hz-link-btn" aria-expanded={inFile} onClick={() => setInFile(!inFile)} data-testid="learning-in-file">
            {inFile ? L.hideFile : L.showInFile}
          </button>
          {inFile && (
            <>
              <p className="m-0 font-mono text-[11.5px] text-mute">{c.path}</p>
              <DiffView diff={diff} />
            </>
          )}
        </div>
      )}
    </div>
  );
}

/** Approve is one tap. Reject asks for an optional reason first. */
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
      <input className="hz-input text-[13px]" placeholder={L.note} value={note} onChange={(e) => setNote(e.target.value)} aria-label={L.note} data-testid="learning-note" autoFocus />
      <div className="hz-request-actions">
        <Button size="sm" type="submit" variant="danger" loading={decision.busy === "reject"} disabled={!!decision.busy} data-testid="learning-reject-confirm">
          {L.reject}
        </Button>
        <Button size="sm" variant="ghost" disabled={!!decision.busy} onClick={onCancel}>
          {t.memory.cancel}
        </Button>
      </div>
    </form>
  );
}

export function LearningDecide({ item, url, onDone, onStale }: { item: Learning; url: string; onDone: (c: Learning) => void; onStale?: () => void }) {
  const decision = useLearningDecision(item, url, onDone, onStale);
  const { busy, failure, decide } = decision;
  const [rejecting, setRejecting] = useState(false);
  return (
    <div className="hz-decide" data-testid="learning-decide">
      {rejecting ? (
        <RejectForm decision={decision} onCancel={() => setRejecting(false)} />
      ) : (
        <>
          <div className="hz-request-actions">
            <Button size="sm" variant="primary" loading={busy === "approve"} disabled={!!busy} onClick={() => void decide("approve")} data-testid="learning-approve">
              {L.approve}
            </Button>
            <Button size="sm" disabled={!!busy} onClick={() => setRejecting(true)} data-testid="learning-reject">
              {L.reject}
            </Button>
          </div>
          <p className="m-0 text-[12.5px] text-mute">{L.reachNote}</p>
        </>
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
