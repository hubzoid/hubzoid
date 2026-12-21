// Quiet lines under an answer for Memory, Learnings, corrections and offers.
// They sit below the answer text and never block typing: one line each, text
// buttons, no box. Tapping the text shows the rest. After a tap the line stays
// and says what happened. The server is the only source of state.
import { createContext, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useAuiState } from "@assistant-ui/react";
import { Brain, Check, ChevronDown, GraduationCap, Loader2, MessageSquareWarning, Sparkles } from "lucide-react";
import { del, get, hubUrl, post } from "../lib/api";
import { t } from "../i18n/en";
import { cx } from "../components/ui";
import { FilesContext } from "./parts";
import { cardPayload, flagText, justKept, statusTone, type Offer } from "../lib/learning";
import { useApp } from "../lib/app-context";
import { displayName } from "../lib/format";
import { ChangeView, LearningDecide, errText, fileName, useLearning, useLearningUndo } from "./LearningChange";

const L = t.learning;
const G = t.signals;

type Act = { label: string; onClick: () => void; busy?: boolean; testid: string };

/** One quiet line: icon, label, the text (one line until tapped), text actions. */
function Line(props: {
  icon: ReactNode;
  label: string;
  text?: string | null;
  struck?: boolean;
  done?: boolean;
  actions?: Act[];
  details?: ReactNode;
  note?: ReactNode;
  failure?: string | null;
  /** After the text: a status word with its dot. */
  badge?: ReactNode;
  testid: string;
  status: string;
  extra?: Record<string, string>;
}) {
  const [open, setOpen] = useState(false);
  const main = useRef<HTMLElement | null>(null);
  const canOpen = !!(props.text || props.details);
  // An action that ends (Undo, Remove, Keep) takes its button away: keep focus on the line.
  useEffect(() => {
    if (document.activeElement === document.body) main.current?.focus();
  }, [props.label]);
  const body = (
    <>
      <span className={cx("hz-line-label", props.done && "is-done")} aria-live="polite">
        {props.label}
      </span>
      {props.text && (
        <span className={cx("hz-line-text", open && "is-open", props.struck && "line-through")} data-testid={`${props.testid}-text`}>
          {props.text}
        </span>
      )}
      {props.badge}
    </>
  );
  return (
    <div className={cx("hz-line", props.done && "is-done")} data-testid={props.testid} data-status={props.status} {...props.extra}>
      <div className="hz-line-row">
        <span className="hz-line-icon">{props.icon}</span>
        {canOpen ? (
          <button ref={(el) => { main.current = el; }} type="button" className="hz-line-main" aria-expanded={open} onClick={() => setOpen(!open)} data-testid={`${props.testid}-open`}>
            {body}
            <ChevronDown size={12} className={cx("hz-line-chev", open && "is-open")} aria-hidden />
          </button>
        ) : (
          <span ref={(el) => { main.current = el; }} className="hz-line-main" tabIndex={-1}>
            {body}
          </span>
        )}
        {!!props.actions?.length && (
          <span className="hz-line-acts">
            {props.actions.map((a) => (
              <button key={a.testid} type="button" className="hz-correction-remove" disabled={a.busy} onClick={a.onClick} data-testid={a.testid}>
                {a.busy ? <Loader2 size={12} className="hz-spin" aria-label={a.label} /> : a.label}
              </button>
            ))}
          </span>
        )}
      </div>
      {props.note && <div className="hz-line-note">{props.note}</div>}
      {open && props.details && <div className="hz-line-details">{props.details}</div>}
      {props.failure && (
        <p className="hz-line-note text-danger" role="alert">
          {props.failure}
        </p>
      )}
    </div>
  );
}

type MemoryPayload = { id: number; text: string; action?: string; replaced?: { id?: number; text: string } | null };

/** What the lines show now, read once when an answer's lines appear: a note
 * undone or a correction removed earlier still reads that way when the chat
 * is opened again. Your own rows only. */
type LineStates = { memories: Record<string, string>; signals: Record<string, string>; offers: Record<string, Offer & { approves?: boolean }> };
const LinesContext = createContext<LineStates | null>(null);

/** Saved to memory, with Undo. A forget shows Undo too, which puts the note back. */
export function MemoryLine({ memory }: { memory: MemoryPayload }) {
  const files = useContext(FilesContext);
  const forgot = memory.action === "deleted";
  const [state, setState] = useState<"saved" | "busy" | "undone">("saved");
  const [failure, setFailure] = useState<string | null>(null);
  const live = useContext(LinesContext);
  useEffect(() => {
    if (!forgot && live?.memories[String(memory.id)] === "deleted") setState("undone");
  }, [live, forgot, memory.id]);
  const undo = async () => {
    setState("busy");
    setFailure(null);
    try {
      if (forgot) {
        await post(hubUrl(files.apiBase, "/api/memories"), { text: memory.text });
      } else {
        await del(hubUrl(files.apiBase, `/api/memories/${memory.id}?undo=1`));
        if (memory.replaced?.text) await post(hubUrl(files.apiBase, "/api/memories"), { text: memory.replaced.text });
      }
      setState("undone");
    } catch (e) {
      setState("saved");
      setFailure(errText(e, G.undoFailed));
    }
  };
  const undone = state === "undone";
  const label = forgot ? (undone ? G.memoryRestored : G.memoryForgotten) : undone ? G.memoryUndone : memory.replaced?.text ? G.memoryUpdated : G.memorySaved;
  return (
    <Line
      testid="memory-card"
      status={undone ? "undone" : "saved"}
      icon={<Brain size={13} aria-hidden />}
      label={label}
      text={memory.text}
      struck={forgot ? !undone : undone}
      done={undone}
      actions={undone ? [] : [{ label: G.memoryUndo, onClick: undo, busy: state === "busy", testid: "memory-undo" }]}
      details={memory.replaced?.text ? <span>{t.memory.replaces(memory.replaced.text)}</span> : null}
      failure={failure}
    />
  );
}

/** The agent's name for a sentence, from the chat's agent. */
function useAgentName(apiBase: string): string {
  const app = useApp();
  const a = app.agents.list.find((x) => x.api_base === apiBase);
  return a ? displayName(a.name) : L.thisAgent;
}

/** "Correction sent to reviewers. They use it to improve the agent." Undo takes it back. Their words are one tap away. */
export function CorrectionLine({ signal }: { signal: { id: number; note?: string | null } }) {
  const files = useContext(FilesContext);
  const agent = useAgentName(files.apiBase);
  const [state, setState] = useState<"noted" | "busy" | "removed">("noted");
  const [failure, setFailure] = useState<string | null>(null);
  const live = useContext(LinesContext);
  useEffect(() => {
    const now = live?.signals[String(signal.id)];
    if (now && now !== "active") setState("removed");
  }, [live, signal.id]);
  const remove = async () => {
    setState("busy");
    setFailure(null);
    try {
      await del(hubUrl(files.apiBase, `/api/signals/${signal.id}`));
      setState("removed");
    } catch (e) {
      setState("noted");
      setFailure(errText(e, G.failed));
    }
  };
  const removed = state === "removed";
  return (
    <Line
      testid="correction-card"
      status={removed ? "removed" : "noted"}
      icon={<MessageSquareWarning size={13} aria-hidden />}
      label={removed ? G.removed : G.noted}
      text={removed ? null : G.notedWhy(agent)}
      done={removed}
      actions={removed ? [] : [{ label: G.remove, onClick: remove, busy: state === "busy", testid: "correction-remove" }]}
      details={signal.note ? <span>“{signal.note}”</span> : null}
      failure={failure}
    />
  );
}

/** One-tap offer. For you: Keep. For the team: Suggest (or Add, when the tap approves at once). */
export function OfferLine({ offer: first }: { offer: Offer & { approves?: boolean } }) {
  const files = useContext(FilesContext);
  const live = useContext(LinesContext);
  const offer = live?.offers[String(first.id)] ?? first;
  const [status, setStatus] = useState(offer.status);
  const [memory, setMemory] = useState<MemoryPayload | null>(null);
  const [learningId, setLearningId] = useState<number | null>(offer.learning_id ?? null);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const me = offer.target === "me";
  useEffect(() => {
    const now = live?.offers[String(first.id)];
    if (!now) return;
    setStatus(now.status);
    if (now.learning_id) setLearningId(now.learning_id);
  }, [live, first.id]);
  const answer = async (what: "accept" | "decline") => {
    setBusy(what);
    setFailure(null);
    try {
      const out = await post<{ status: string; learning_id?: number | null; memory?: { id: number; text: string }; learning?: { id: number } }>(
        hubUrl(files.apiBase, `/api/offers/${offer.id}/${what}`),
        what === "accept" ? { digest: offer.digest } : {},
      );
      setStatus(out.status ?? (what === "accept" ? "accepted" : "declined"));
      if (out.memory) setMemory(out.memory);
      setLearningId(out.learning?.id ?? out.learning_id ?? null);
    } catch (e) {
      setFailure(errText(e, G.failed));
    } finally {
      setBusy(null);
    }
  };
  // After the tap the line becomes what the tap made.
  if (memory) return <MemoryLine memory={memory} />;
  if (learningId) return <LearningLine id={learningId} />;
  const open = status === "offered";
  const declined = status === "declined";
  return (
    <Line
      testid="offer-card"
      status={status}
      extra={{ "data-target": offer.target }}
      icon={<Sparkles size={13} aria-hidden />}
      label={declined ? G.declined : status === "accepted" ? (me ? G.accepted : G.sent) : me ? G.offerMe : G.offerTeam}
      text={offer.new_text}
      done={!open}
      actions={
        open
          ? [
              { label: me ? G.accept : offer.approves ? G.acceptNow : G.acceptTeam, onClick: () => answer("accept"), busy: busy === "accept", testid: "offer-accept" },
              { label: G.decline, onClick: () => answer("decline"), busy: busy === "decline", testid: "offer-decline" },
            ]
          : []
      }
      note={open && !me && offer.approves ? G.acceptNowNote : null}
      details={!me && offer.path ? <span className="text-[12px]">{G.offerWhere(fileName(offer.path))}</span> : null}
      failure={failure}
    />
  );
}

/** A learning this answer suggested. Withdraw while it waits. Reviewers can review it in place. */
export function LearningLine({ id }: { id: number }) {
  const files = useContext(FilesContext);
  const { item, setItem, error, load, url } = useLearning(files.apiBase, id);
  const undo = useLearningUndo(item, url, setItem);
  const [reviewing, setReviewing] = useState(false);
  if (error)
    return (
      <p className="hz-line text-mute" data-testid="learning-card">
        {error}
      </p>
    );
  if (!item)
    return (
      <div className="hz-line" data-testid="learning-card" aria-busy>
        <div className="hz-line-row">
          <span className="hz-line-icon">
            <Loader2 size={13} className="hz-spin" aria-hidden />
          </span>
          <span className="hz-line-label">{L.loading}</span>
        </div>
      </div>
    );
  const pending = item.status === "pending";
  const kept = justKept(item);
  // "Learning suggested: <title> · Waiting for review", the same words as the page.
  // A stop or an edit is its own row: say what it asks for, and once approved what it did.
  const label = item.change === "retire"
    ? pending ? L.lineStopAsked : item.status === "approved" ? L.lineStopped : item.status === "withdrawn" ? G.withdrawn : L.lineChangeRejected
    : item.change === "edit"
      ? pending ? L.lineEditAsked : item.status === "approved" ? L.lineEdited : item.status === "withdrawn" ? G.withdrawn : L.lineChangeRejected
      : pending ? L.lineSuggested : item.status === "approved" ? L.lineAdded : item.status === "retired" ? L.lineStopped
        : item.status === "withdrawn" ? G.withdrawn : L.lineRejected;
  // An approved change row's own status is "approved"; show what it means for the learning.
  const shown = item.change === "retire" && item.status === "approved" ? "retired" : item.status;
  const actions: Act[] = [];
  if (pending && item.can_review) actions.push({ label: reviewing ? L.hide : L.review, onClick: () => setReviewing(!reviewing), testid: "learning-review" });
  if (pending && !item.can_review) actions.push({ label: L.lineOpen, onClick: () => window.location.assign(`/settings#/me/learnings?${files.apiBase ? `agent=${encodeURIComponent(files.apiBase)}&` : ""}id=${item.id}`), testid: "learning-open" });
  if (item.mine && (pending || kept)) actions.push({ label: pending ? L.withdraw : L.undo, onClick: undo.run, busy: undo.busy, testid: "learning-undo" });
  return (
    <>
      <Line
        testid="learning-card"
        status={item.status}
        icon={item.status === "approved" && item.change !== "retire" ? <Check size={13} aria-hidden /> : <GraduationCap size={13} aria-hidden />}
        label={label}
        text={item.label || item.title}
        badge={
          <span className={cx("hz-status hz-line-status", `is-${statusTone(shown)}`)} data-testid="learning-card-status">
            <i aria-hidden />
            {L.status[shown] ?? shown}
          </span>
        }
        done={!pending && !kept}
        actions={actions}
        note={item.can_review && pending && item.flags.length > 0 ? <span data-testid="learning-flags">{`${L.flags}: ${flagText(item.flags)}`}</span> : null}
        details={reviewing ? null : <ChangeView base={files.apiBase} item={item} compact />}
        failure={undo.failure}
      />
      {reviewing && pending && (
        <div className="hz-line-review" data-testid="learning-review-panel">
          <ChangeView base={files.apiBase} item={item} compact />
          <LearningDecide
            item={item}
            url={url}
            onDone={(c) => {
              setItem(c);
              setReviewing(false);
            }}
            onStale={() => void load()}
          />
        </div>
      )}
    </>
  );
}

type Card = { key: string; node: ReactNode; order: number };

/** Every line the tool calls of one answer asked for, once each, in a calm order. */
function cardsFor(content: readonly unknown[]): Card[] {
  const seen = new Map<string, Card>();
  const add = (key: string, order: number, node: ReactNode) => {
    if (!seen.has(key)) seen.set(key, { key, node, order });
  };
  for (const part of content) {
    const p = part as { type?: string; result?: unknown; isError?: boolean };
    if (p.type !== "tool-call" || p.isError || p.result === undefined) continue;
    const c = cardPayload(p.result);
    if (!c) continue;
    if (c.signal) add(`signal:${(c.signal as { id: number }).id}`, 0, <CorrectionLine signal={c.signal as { id: number; note?: string }} />);
    if (c.memory) {
      const m = c.memory as MemoryPayload;
      add(`memory:${m.id}:${m.action ?? "saved"}`, 1, <MemoryLine memory={m} />);
    }
    if (c.learning) {
      const lid = (c.learning as { id: number }).id;
      add(`learning:${lid}`, 2, <LearningLine id={lid} />);
    }
    if (c.offer) {
      const o = c.offer as Offer;
      // An offer already turned into a learning shows once, as the learning.
      if (o.learning_id && seen.has(`learning:${o.learning_id}`)) continue;
      add(`offer:${o.id}`, 3, <OfferLine offer={o} />);
    }
  }
  return [...seen.values()].sort((a, b) => a.order - b.order);
}

/** The lines under one answer, after its text and above its action bar. */
export function LearningFooter() {
  const files = useContext(FilesContext);
  const content = useAuiState((s) => s.message.content);
  const cards = useMemo(() => cardsFor(content as readonly unknown[]), [content]);
  const query = useMemo(() => {
    const ids = (kind: string) => cards.filter((c) => c.key.startsWith(`${kind}:`)).map((c) => c.key.split(":")[1]);
    const q = new URLSearchParams({ memories: ids("memory").join(","), signals: ids("signal").join(","), offers: ids("offer").join(",") });
    return cards.some((c) => !c.key.startsWith("learning:")) ? q.toString() : "";
  }, [cards]);
  const [live, setLive] = useState<LineStates | null>(null);
  useEffect(() => {
    if (!query) return;
    let on = true;
    get<LineStates>(hubUrl(files.apiBase, `/api/chat-lines?${query}`), { quiet401: true }).then(
      (r) => on && setLive(r),
      () => undefined,
    );
    return () => {
      on = false;
    };
  }, [files.apiBase, query]);
  if (!cards.length) return null;
  return (
    <LinesContext.Provider value={live}>
      <div className="hz-lines" data-testid="learning-footer">
        {cards.map((c) => (
          <div key={c.key}>{c.node}</div>
        ))}
      </div>
    </LinesContext.Provider>
  );
}

// The review notice: shown on every chat with an agent while anyone holds
// "Review conversations" on it. Asked once a minute per agent at most.
const noticeCache = new Map<string, { at: number; text: string | null }>();

export function ReviewNotice({ apiBase }: { apiBase: string }) {
  const hit = noticeCache.get(apiBase);
  const [text, setText] = useState<string | null>(hit?.text ?? null);
  // Asked again each minute, so a grant made while a chat is open shows up.
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const timer = window.setInterval(() => setTick((n) => n + 1), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  useEffect(() => {
    const cached = noticeCache.get(apiBase);
    if (cached && Date.now() - cached.at < 60_000) return setText(cached.text);
    let live = true;
    get<{ active: boolean; text: string | null }>(hubUrl(apiBase, "/api/review/notice"), { quiet401: true }).then(
      (r) => {
        noticeCache.set(apiBase, { at: Date.now(), text: r.active ? r.text : null });
        if (live) setText(r.active ? r.text : null);
      },
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, [apiBase, tick]);
  if (!text) return null;
  return (
    <p className="hz-review-notice" data-testid="review-notice">
      <span>{t.review.notice}</span> <a href="/settings#/me/memory?privacy=1">{t.review.noticeMore}</a>
    </p>
  );
}
