// Dreaming on the Learnings page. One status card that always reads as one
// true sentence, with the weekly switch in it and Stop while a run is going.
// Then the last run in numbers (with the bar a topic must reach on hover), questions waiting,
// and past runs that each say what kind of run it was and what came of it.
// Open a run to see what it read, what it found and what it did, with each
// topic's progress toward a suggestion. Dreaming never decides.
import { useCallback, useEffect, useState } from "react";
import { CalendarClock, Eye, Info, MessageSquare, Play, Sparkles, Square } from "lucide-react";
import { ApiError, enc, get, hubUrl, post, put } from "../lib/api";
import { t } from "../i18n/en";
import { BackButton, Button, Notice, Tip, cx } from "../components/ui";
import { toast } from "../components/toast";
import { useApp } from "../lib/app-context";
import { useNames } from "../lib/people";
import { runKind, statusTone, when, whenAt, whenFull, type DreamRun, type DreamStatus, type DreamTopic } from "../lib/learning";

const D = t.dreaming;
const errText = (e: unknown, fallback: string) => (e instanceof ApiError && e.hasServerMessage ? e.message : fallback);
const going = (r: DreamRun) => r.state === "queued" || r.state === "running";
const ts = (v: number | null | undefined) => (v ? v * 1000 : Date.now());
const minutes = (r: DreamRun) => Math.max(0, Math.floor((Date.now() - ts(r.started_at ?? r.created_at)) / 60_000));

/** A topic close to the bar: within 10 points of strength and at most one short of any floor
 *  (an older run has no strength: one correction or one person short). */
const nearFloors = (x: DreamTopic) => x.seen + 1 >= x.need_seen && x.people + 1 >= x.need_people;
const close = (x: DreamTopic) => !x.state && !x.ready && x.topic !== "unknown" && (x.score !== undefined && x.need_score !== undefined
  ? x.score + 0.1 >= x.need_score && nearFloors(x)
  : x.need_seen > 0 && nearFloors(x));
const pts = (v: number) => Math.round(v * 100);

/** The topics still worth watching: one whose learning was approved since is done. */
const watchedTopics = (r?: DreamRun) => (r?.summary?.topics ?? []).filter((x) => x.state !== "approved");
/** Suggestions a reviewer still has to decide, and those approved. A server before 2.2.7 doesn't say. */
const approvedCount = (r: DreamRun) => (r.summary?.proposed ?? []).filter((p) => p.status === "approved").length;
const allDecided = (r: DreamRun) => (r.summary?.proposed ?? []).every((p) => p.status && p.status !== "pending");

/** The run's short result, for its row and its page. */
/** What a topic's strength rests on, as one sentence: "2 people pointed out a wrong fact or rule in 2 chats."
 *  The parts come from the server as short phrases; anything unexpected is listed as it came. */
export function reasonSentence(reasons: string[]): string {
  const left = [...reasons];
  const take = (test: (r: string) => boolean) => {
    const i = left.findIndex(test);
    return i < 0 ? undefined : left.splice(i, 1)[0];
  };
  const who = take((r) => /^\d+ (person|people)$/.test(r));
  const chats = take((r) => /^in \d+ chats$/.test(r));
  const how = take((r) => ["said so", "shown, not said", "seen in the chat only"].includes(r));
  const what = take((r) => ["a wrong fact or rule", "time lost", "friction"].includes(r));
  if (!who || !what) return reasons.join(", ");
  const verb = how === "said so" ? "pointed out" : how === "shown, not said" ? "ran into" : "hit";
  const thing = what === "time lost" ? "lost time" : what;
  const rest = left.map((r) => r.charAt(0).toUpperCase() + r.slice(1)).join(". ");
  return `${who.charAt(0).toUpperCase() + who.slice(1)} ${verb} ${thing}${chats ? ` ${chats}` : ""}.${rest ? ` ${rest}.` : ""}`;
}

function runHeadline(r: DreamRun): { text: string; tone: "ok" | "info" | "muted" | "bad" } {
  const s = r.summary;
  if (going(r)) return { text: D.headline.going, tone: "info" };
  if (r.state === "failed" || r.state === "cancelled") return { text: D.headline.stopped, tone: r.state === "failed" ? "bad" : "muted" };
  if (runKind(r) === "preview") return { text: D.headline.preview, tone: "muted" };
  const n = s?.proposed?.length ?? 0;
  if (n) return { text: approvedCount(r) === n ? D.headline.approved(n) : D.headline.proposed(n), tone: "ok" };
  if (s?.questions?.length) return { text: D.headline.questions, tone: "info" };
  if (s?.result === "nothing new") return { text: D.headline.nothing, tone: "muted" };
  return { text: D.headline.none, tone: "muted" };
}

/** What it read, what it found and what it did, in one or two sentences. */
function runSentence(r: DreamRun, agent: string): string {
  const s = r.summary ?? {};
  const S = D.sentence;
  if (going(r)) return S.going;
  // Suggestions are saved one by one, so a run that stopped may have made some.
  if (r.state === "cancelled" || r.state === "failed") {
    const made = s.proposed?.length ?? 0;
    return (r.state === "cancelled" ? S.cancelled : S.failed) + (made ? S.proposed(made) : S.stoppedCheck);
  }
  if (runKind(r) === "preview") {
    return S.preview(s.would_read_chats ?? s.new?.chats ?? 0, s.would_make_model_calls ?? 0) + S.previewReady(s.topics_ready?.length ?? 0) + S.previewSaved;
  }
  if (s.result === "nothing new") return S.nothing;
  const topics = s.topics?.length ?? s.progress?.length ?? 0;
  const proposed = s.proposed?.length ?? 0;
  const questions = s.questions?.length ?? 0;
  const ready = (s.topics ?? []).filter((x) => x.ready).length;
  return S.read(r.chats_read ?? s.new?.chats ?? 0, s.new?.signals ?? 0) + S.found(topics, agent)
    + (proposed ? (allDecided(r) ? S.decided(proposed, approvedCount(r)) : S.proposed(proposed)) : questions ? S.questions(questions)
      : ready ? S.readyNone(ready) : S.none);
}

type Props = {
  base: string;
  /** The agent's id for a link, when there is more than one agent. */
  agent?: string;
  agentName: string;
  canChange: boolean;
  onChanged?: () => void;
  onOpenLearning: (id: number) => void;
  onOpenInbox?: () => void;
  onSuggest?: (title: string) => void;
  /** The run the address names, and opening or closing one. */
  openRun: number | null;
  onOpenRun: (id: number | null) => void;
};

export function DreamingPanel({ base, agent, agentName, canChange, onChanged, onOpenLearning, onOpenInbox, onSuggest, openRun: open, onOpenRun: setOpen }: Props) {
  const app = useApp();
  const [status, setStatus] = useState<DreamStatus | null>(null);
  const [runs, setRuns] = useState<DreamRun[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // A run a link names may be older than the list.
  const [older, setOlder] = useState<DreamRun | null>(null);
  const nameOf = useNames(base, [status?.running?.requested_by, ...(runs ?? []).map((r) => r.requested_by)]);

  const load = useCallback(async () => {
    try {
      const [s, r] = await Promise.all([
        get<DreamStatus>(hubUrl(base, "/api/dreaming")),
        get<{ runs: DreamRun[] }>(hubUrl(base, "/api/dreaming/runs")),
      ]);
      setStatus(s);
      setRuns(r.runs);
      setError(null);
    } catch (e) {
      setError(errText(e, t.learning.loadFailed));
    }
  }, [base]);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (open === null || !runs || runs.some((r) => r.id === open) || older?.id === open) return;
    get<DreamRun>(hubUrl(base, `/api/dreaming/runs/${open}`)).then(setOlder, () => setOpen(null));
  }, [base, open, runs]); // eslint-disable-line react-hooks/exhaustive-deps
  // While a run is going, keep the card and the list current.
  useEffect(() => {
    if (!status?.running && !runs?.some(going)) return;
    const timer = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(timer);
  }, [status, runs, load]);

  const run = async (dryRun: boolean) => {
    setBusy(dryRun ? "dry" : "run");
    try {
      const out = await post<DreamRun>(hubUrl(base, "/api/dreaming/run"), { dry_run: dryRun });
      await load();
      if (dryRun && out?.id) setOpen(out.id);
    } catch (e) {
      toast(errText(e, t.learning.unknownOutcome), "error");
    } finally {
      setBusy(null);
    }
  };
  const cancel = async (id: number) => {
    setBusy("stop");
    try {
      await post(hubUrl(base, `/api/dreaming/runs/${id}/cancel`), {});
      await load();
    } catch (e) {
      toast(errText(e, t.learning.unknownOutcome), "error");
    } finally {
      setBusy(null);
    }
  };
  const weekly = async (on: boolean) => {
    setBusy("switch");
    try {
      await put(hubUrl(base, "/api/learning/settings"), { key: "dreaming", on });
      await load();
      onChanged?.();
    } catch (e) {
      toast(errText(e, t.learning.switchFailed), "error");
    } finally {
      setBusy(null);
    }
  };

  if (error) return <Notice tone="error">{error}</Notice>;
  if (!status || !runs) return <p className="text-mute">{t.learning.loading}</p>;

  const opened = open !== null ? runs.find((r) => r.id === open) ?? (older?.id === open ? older : undefined) : undefined;
  if (opened) return <RunPage run={opened} agent={agent} agentName={agentName} asked={new Set((status.questions ?? []).map((q) => q.topic))} onBack={() => setOpen(null)} onOpenLearning={onOpenLearning} onSuggest={onSuggest} />;

  const now = status.running ?? runs.find(going) ?? null;
  const me = app.user?.email?.toLowerCase();
  const nowLine = now
    ? runKind(now) === "weekly"
      ? D.goingWeekly(D.minutes(minutes(now)))
      : !now.requested_by || now.requested_by.toLowerCase() === me
        ? D.goingMine(D.minutes(minutes(now)))
        : D.goingOther(nameOf(now.requested_by), D.minutes(minutes(now)))
    : null;
  // The last finished run over the team's chats gives the numbers: not a preview, one chat or one subject.
  const last = runs.find((r) => r.state === "done" && runKind(r) !== "preview" && runKind(r) !== "chat" && !r.focus);
  const topics = watchedTopics(last);
  // A run from before 2.2.7 counted topics only in words, or not at all: never show that as "none".
  const counted = !last || !!last.summary?.topics;
  const watched = counted ? topics.length : last.summary?.progress?.length || null;
  // The bar the last run measured against (a hub one person uses needs fewer), else the settings.
  const bar = topics.find((x) => x.need_seen > 0) ?? { need_people: status.limits.min_people, need_seen: status.limits.min_incidents };
  const questions = new Map<string, string>((status.questions ?? []).map((q) => [q.topic, q.question]));

  return (
    <div className="flex flex-col gap-4" data-testid="dreaming">
      <section className="hz-dream-card" data-testid="dreaming-card">
        <div className="hz-dream-say min-w-0">
          <p className="m-0 flex flex-wrap items-center gap-2 text-[15px] font-medium text-ink" data-testid="dreaming-state">
            <Sparkles size={15} aria-hidden className="text-accent" />
            {status.on ? D.weeklyOn : D.weeklyOff}
            {nowLine && <span className="hz-dream-badge" data-testid="dreaming-going" title={whenFull(now?.started_at ?? now?.created_at)}>{nowLine}</span>}
          </p>
          <p className="m-0 mt-1 text-[13px] text-secondary">
            {status.on && <>{D.schedule(status.schedule)} {status.next_due && !now ? `${D.next(when(status.next_due))} ` : ""}</>}
            {D.lede(agentName)}
          </p>
          {status.paused_until && <p className="m-0 mt-1 text-[13px] text-danger">{D.paused(when(status.paused_until))}</p>}
        </div>
        <div className="hz-dream-acts flex flex-wrap items-center gap-2">
          {/* Only for people who may change it; the sentence above already says whether weekly runs are on. */}
          {canChange && (
            <label className="mr-2 flex items-center gap-2 text-[13px] text-ink">
              <button type="button" role="switch" aria-checked={status.on} aria-label={D.runWeekly} className="hz-switch-btn"
                disabled={busy === "switch"} onClick={() => weekly(!status.on)} data-testid="dreaming-weekly">
                <span className={cx("hz-switch", status.on && "is-on")} aria-hidden />
              </button>
              {D.runWeekly}
            </label>
          )}
          {now ? (
            <Button size="sm" icon={<Square size={13} aria-hidden />} loading={busy === "stop"} onClick={() => cancel(now.id)} data-testid="dreaming-cancel">
              {D.stopRun}
            </Button>
          ) : (
            <>
              <Button size="sm" variant="primary" icon={<Play size={14} aria-hidden />} loading={busy === "run"} disabled={!!busy} onClick={() => run(false)} data-testid="dreaming-run">
                {D.runNow}
              </Button>
              <Button size="sm" icon={<Eye size={14} aria-hidden />} loading={busy === "dry"} disabled={!!busy} onClick={() => run(true)} title={D.dryRunNote} data-testid="dreaming-dry">
                {D.dryRun}
              </Button>
            </>
          )}
        </div>
      </section>

      {/* The same strip of numbers as Usage. The rule for a suggestion is a hover on the number it explains. */}
      <ul className="hz-usage-stats is-four !mb-0" data-testid="dreaming-stats">
        <Stat n={last?.summary?.proposed?.length ?? 0} label={D.stats.suggested} />
        <Stat n={watched} label={D.stats.watching} />
        <Stat n={counted ? topics.filter(close).length : null} label={D.stats.close}
          hint={`${status.limits.min_score !== undefined ? D.barScore : D.bar(bar.need_people, bar.need_seen)}${onSuggest ? D.barHint : ""}`} />
        <Stat n={status.waiting_proposals} label={D.stats.waiting} onClick={status.waiting_proposals > 0 ? onOpenInbox : undefined} />
      </ul>

      {questions.size > 0 && (
        <section className="flex flex-col gap-2" data-testid="dreaming-questions">
          <h3 className="m-0 text-[14px] font-medium text-ink">{D.questions}</h3>
          {[...questions.entries()].map(([topic, question]) => (
            <Question key={topic} base={base} topic={topic} question={question} onAnswered={(id) => (load(), id && onOpenLearning(id))} />
          ))}
        </section>
      )}

      <section className="flex flex-col gap-1" data-testid="dreaming-runs">
        <h3 className="m-0 text-[14px] font-medium text-ink">{D.runs}</h3>
        {runs.length === 0 ? (
          <p className="m-0 text-[13px] text-mute">{D.noRuns}</p>
        ) : (
          <div className="hz-dream-runs" role="table" aria-label={D.runs}>
            <div className="hz-dream-run is-head" role="row">
              <span role="columnheader">{D.cols.when}</span>
              <span role="columnheader">{D.cols.kind}</span>
              <span role="columnheader">{D.cols.what}</span>
              <span />
            </div>
            {runs.map((r) => {
              const h = runHeadline(r);
              const proposed = r.summary?.proposed ?? [];
              return (
                <div key={r.id} className={cx("hz-dream-run", !going(r) && "is-link")} role="row" data-testid="dreaming-run-row" data-kind={runKind(r)}
                  onClick={(e) => !going(r) && !(e.target as Element).closest("button") && setOpen(r.id)}>
                  <span role="cell" className="font-semibold text-ink" title={whenFull(r.started_at ?? r.created_at)}>{whenAt(r.started_at ?? r.created_at)}</span>
                  <span role="cell"><RunKindBadge run={r} /></span>
                  <span role="cell" className="min-w-0">
                    <span className={cx("hz-status", `is-${h.tone}`)}><i aria-hidden />{h.text}</span>
                    <span className="mt-0.5 block text-[13px] text-secondary">
                      {proposed.length ? proposed.map((p) => p.title || p.topic).filter(Boolean).join(" · ") : runSentence(r, agentName)}
                    </span>
                    {plainProblem(r) && <span className="block text-[13px] text-danger">{plainProblem(r)}</span>}
                  </span>
                  <span role="cell" className="hz-dream-topic-act flex items-center justify-end gap-2">
                    {going(r) ? (
                      <Button size="sm" loading={busy === "stop"} onClick={() => cancel(r.id)}>{D.stop}</Button>
                    ) : (
                      <Button size="sm" onClick={() => setOpen(r.id)} data-testid="dreaming-run-open">{D.open}</Button>
                    )}
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}

function Stat({ n, label, hint, onClick }: { n: number | null; label: string; hint?: string; onClick?: () => void }) {
  const value = <span className="hz-usage-stat-value" title={n === null ? D.stats.unknown : undefined}>{n ?? "–"}</span>;
  if (hint) {
    return (
      <Tip label={hint}>
        <li tabIndex={0} aria-label={`${label}: ${n ?? D.stats.unknown}. ${hint}`} data-testid="dreaming-bar">
          <span className="hz-usage-stat-label flex items-center gap-1.5">{label} <Info size={13} aria-hidden /></span>
          {value}
        </li>
      </Tip>
    );
  }
  return (
    <li>
      <span className="hz-usage-stat-label">{label}</span>
      <span className="hz-usage-stat-row !items-center">
        {value}
        {onClick && <Button size="sm" onClick={onClick} data-testid="dreaming-waiting">{t.learning.review}</Button>}
      </span>
    </li>
  );
}

const KIND_ICONS = { weekly: CalendarClock, manual: Play, preview: Eye, chat: MessageSquare } as const;

/** What kind of run it was, as the same badge To review uses. Weekly runs, the ones Dreaming starts itself, stand out. */
function RunKindBadge({ run: r }: { run: DreamRun }) {
  const kind = runKind(r);
  const Icon = KIND_ICONS[kind as keyof typeof KIND_ICONS] ?? Play;
  return (
    <span className={cx("hz-kind", kind === "weekly" ? "is-weekly" : "is-agent")} data-testid="dreaming-kind">
      <Icon size={14} aria-hidden /> {D.kinds[kind] ?? kind}
    </span>
  );
}

/** A run's own reason in words. A raw program error stays on the run's page, under its sentence. */
const plainProblem = (r: DreamRun) => (r.problem && !/^(Interrupted|\w*(Error|Exception):)/.test(r.problem) ? r.problem : null);

/** One run: what it read, what it found, what it did, and each topic's progress. */
function RunPage({ run: r, agent, agentName, asked, onBack, onOpenLearning, onSuggest }: { run: DreamRun; agent?: string; agentName: string; asked: Set<string>; onBack: () => void; onOpenLearning: (id: number) => void; onSuggest?: (title: string) => void }) {
  const [all, setAll] = useState(false);
  const nameOf = useNames(undefined, [r.requested_by]);
  const s = r.summary ?? {};
  const h = runHeadline(r);
  const kind = runKind(r);
  const topics = watchedTopics(r);
  const took = r.finished_at && r.started_at ? Math.round((r.finished_at - r.started_at) / 60) : null;
  // One bar for the whole table only when every topic has the same one (a topic only one person
  // raised on a hub one person uses needs fewer: its own row says so).
  const scored = topics.some((x) => x.score !== undefined);
  const bars = new Set(topics.filter((x) => x.need_seen > 0).map((x) => `${x.need_seen}/${x.need_people}`));
  const need = !scored && bars.size === 1 ? topics.find((x) => x.need_seen > 0) : undefined;
  const needScore = scored ? topics.find((x) => x.need_score !== undefined)?.need_score : undefined;
  const shown = all ? topics : topics.slice(0, 8);
  const cap = (x: string) => x.charAt(0).toUpperCase() + x.slice(1);
  return (
    <div className="flex flex-col gap-3" data-testid="dreaming-run">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="hz-detail-head">
            <BackButton label={D.back} onClick={onBack} testId="dreaming-run-back" />
            <h3 className="m-0 flex flex-wrap items-center gap-2.5 text-[16px] font-medium text-ink"><RunKindBadge run={r} />{D.runOn(whenFull(r.started_at ?? r.created_at))}</h3>
          </div>
          <p className="m-0 mt-1.5 text-[13px] text-mute">
            {[kind === "weekly" ? D.startedWeekly : D.startedBy(nameOf(r.requested_by) || "—"),
              took !== null ? D.took(took) : null, kind !== "preview" ? D.calls(r.model_calls ?? s.model_calls ?? 0) : null].filter(Boolean).join(" · ")}
          </p>
        </div>
        <span className={cx("hz-status", `is-${h.tone}`)}><i aria-hidden />{h.text}</span>
      </div>
      <div className="hz-dream-card flex-col !items-start" data-testid="dreaming-run-summary">
        <p className="m-0 text-[14px] leading-relaxed text-ink">{runSentence(r, agentName)}</p>
        {r.problem && <p className="m-0 text-[12.5px] text-danger">{r.problem}</p>}
      </div>
      {(s.proposed ?? []).length > 0 && (
        <section className="flex flex-col gap-1">
          <h4 className="m-0 text-[13.5px] font-medium text-ink">{D.proposedTitle}</h4>
          <ul className="hz-dream-runs m-0 list-none p-0">
            {s.proposed!.map((p) => (
              <li key={p.learning_id} className="flex items-center justify-between gap-4 border-b border-line px-3 py-2.5">
                <span className="min-w-0 font-semibold text-ink">{p.title || p.topic || t.learning.cardTitle(p.learning_id)}</span>
                <span className="flex flex-none items-center gap-4">
                  {p.status && <span className={cx("hz-status", `is-${statusTone(p.status)}`)} data-testid="dreaming-proposed-status"><i aria-hidden />{p.status === "approved" ? t.learning.approvedWord : t.learning.status[p.status] ?? p.status}</span>}
                  <Button size="sm" variant={p.status === "pending" ? "primary" : "secondary"} onClick={() => onOpenLearning(p.learning_id)} data-testid="dreaming-proposed-open">{p.status === "pending" ? t.learning.review : D.open}</Button>
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
      {topics.length > 0 ? (
        <section className="flex flex-col gap-1" data-testid="dreaming-topics">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h4 className="m-0 text-[13.5px] font-medium text-ink">{D.topics}</h4>
            {need && <span className="text-[12.5px] text-mute">{D.needs(need.need_seen, need.need_people)}</span>}
            {needScore !== undefined && <span className="text-[12.5px] text-mute" title={D.barScore}>{D.needsScore(pts(needScore))}</span>}
          </div>
          <div className="hz-dream-topics" role="table" aria-label={D.topics}>
            <div className="hz-dream-topic is-head" role="row">
              <span role="columnheader">{D.topicCols.topic}</span>
              <span role="columnheader">{scored ? D.topicCols.strength : D.topicCols.corrections}</span>
              <span role="columnheader">{scored ? D.topicCols.seen : D.topicCols.people}</span>
              <span />
            </div>
            {shown.map((x) => (
              <div key={x.topic} className="hz-dream-topic" role="row" data-testid="dreaming-topic">
                <span role="cell" className="min-w-0">
                  <span className="block font-semibold text-ink">{x.topic === "unknown" ? D.noSubject : cap(x.topic)}</span>
                  {/* A teammate's chat is read through Review conversations (logged), never as a member. */}
                  {x.chat && <a className="text-[12.5px]" href={`/settings#/me/conversations?${agent ? `agent=${enc(agent)}&` : ""}id=${enc(x.chat)}`}>{D.openChat}</a>}
                </span>
                {x.topic === "unknown" ? (<>
                  {/* Trouble with no subject, such as a thumbs down with no words: it never becomes a suggestion by itself. */}
                  <span role="cell" className="text-[12px] text-mute">{D.noSubjectHint}</span>
                  <span role="cell" className="tabular-nums text-secondary">{D.seenBy(x.seen, x.people)}</span>
                </>) : x.score !== undefined && x.need_score !== undefined ? (<>
                  {/* Strength against the bar; what it rests on is the hover and the line under it. */}
                  <span role="cell" className="min-w-0" title={(x.reasons ?? []).join(", ")}>
                    <Bar n={pts(x.score)} of={pts(x.need_score)} scale bare />
                    {(x.reasons ?? []).length > 0 && <span className="block text-[12px] text-mute">{reasonSentence(x.reasons!)}</span>}
                  </span>
                  <span role="cell" className="tabular-nums text-secondary">{D.seenBy(x.seen, x.people)}
                    {/* Strong enough but short of a floor the hub set: say which. */}
                    {!x.ready && x.topic !== "unknown" && x.score >= x.need_score && (x.seen < x.need_seen || x.people < x.need_people) && (
                      <span className="block text-[12px] text-mute">{D.needsFloor(Math.max(0, x.need_seen - x.seen), Math.max(0, x.need_people - x.people))}</span>)}
                  </span>
                </>) : (<>
                  <Bar n={x.seen} of={x.need_seen} />
                  <Bar n={x.people} of={x.need_people} />
                </>)}
                <span role="cell" className="flex items-center justify-end gap-3">
                  {x.state ? <span className={cx("hz-status", x.state === "rejected" ? "is-bad" : "is-warn")}><i aria-hidden />{D.state[x.state]}</span>
                    : asked.has(x.topic) ? <span className="hz-status is-warn" data-testid="dreaming-topic-asked"><i aria-hidden />{D.needsAnswer}</span>
                    : x.ready && <span className="hz-status is-ok"><i aria-hidden />{D.ready}</span>}
                  {/* A question about it waits: answer it first, on the Dreaming page. */}
                  {!x.state && asked.has(x.topic) && <Button size="sm" onClick={onBack} data-testid="dreaming-topic-answer">{D.answer}</Button>}
                  {/* One learning a topic: Suggest only while nothing about it is waiting or decided. */}
                  {x.state && x.learning_id && <Button size="sm" onClick={() => onOpenLearning(x.learning_id!)} data-testid="dreaming-topic-open">{D.open}</Button>}
                  {!x.state && !asked.has(x.topic) && x.topic !== "unknown" && onSuggest && (
                    <Button size="sm" onClick={() => onSuggest(cap(x.topic))} data-testid="dreaming-topic-suggest">{D.suggest}</Button>
                  )}
                </span>
              </div>
            ))}
          </div>
          {topics.length > shown.length && (
            <p className="m-0 text-[12.5px] text-mute">
              {D.more(topics.length - shown.length)} ·{" "}
              <button type="button" className="hz-link-btn !p-0" onClick={() => setAll(true)}>{D.showAll(topics.length)}</button>
            </p>
          )}
        </section>
      ) : (s.topics ?? []).length > 0 ? (
        <p className="m-0 text-[13px] text-secondary" data-testid="dreaming-learned">{D.learned}</p>
      ) : null}
      {(s.progress ?? []).length > 0 && (
        // The run's own notes: why a ready topic got no suggestion (a limit, one
        // already waiting). A run from before 2.2.7 has only these.
        <details className="text-[12.5px] text-mute" open={!s.topics?.length} data-testid="dreaming-details">
          <summary className="cursor-pointer">{D.oldDetails}</summary>
          <ul className="m-0 pl-5">{s.progress!.map((p) => <li key={p}>{p}</li>)}</ul>
        </details>
      )}
    </div>
  );
}

/** Counts fill toward their bar. A strength (``scale``) is drawn on 0 to 100 with
 *  a mark at the bar, so 90 and 70 don't both look full. */
function Bar({ n, of, bare, scale }: { n: number; of: number; bare?: boolean; scale?: boolean }) {
  const pct = scale ? Math.min(100, Math.max(0, n)) : of > 0 ? Math.min(100, Math.round((n / of) * 100)) : 0;
  return (
    <span role={bare ? undefined : "cell"} className="hz-dream-bar" aria-label={scale ? `${n}. ${D.needsScore(of)}` : of ? D.of(n, of) : String(n)}>
      <span className="hz-dream-bar-track"><span style={{ width: `${pct}%` }} />
        {scale && of > 0 && <i className="hz-dream-bar-mark" style={{ left: `${Math.min(100, of)}%` }} aria-hidden />}</span>
      <span className="tabular-nums">{of && !scale ? D.of(n, of) : n}</span>
    </span>
  );
}

function Question({ base, topic, question, onAnswered }: { base: string; topic: string; question: string; onAnswered: (learningId: number | null) => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async () => {
    setBusy(true);
    try {
      const out = await post<{ learning_id?: number; skipped?: string; resolved?: boolean }>(hubUrl(base, `/api/dreaming/questions/${enc(topic)}`), { text });
      toast(out.learning_id ? D.answered : D.answerNoLearning(out.skipped ?? ""), out.learning_id ? undefined : "error");
      // A refused answer keeps the question and what was typed, to change and send again.
      if (out.learning_id || out.resolved) onAnswered(out.learning_id ?? null);
    } catch (e) {
      toast(errText(e, t.learning.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="flex flex-col gap-1.5 rounded-[10px] border border-line p-3" data-testid="dreaming-question">
      <p className="m-0 text-[13px] text-ink">{question}</p>
      <div className="flex gap-2">
        <input className="hz-input flex-1 text-[13.5px]" placeholder={D.answerPlaceholder} value={text} onChange={(e) => setText(e.target.value)} aria-label={D.answerPlaceholder} data-testid="dreaming-answer" />
        <Button size="sm" loading={busy} disabled={!text.trim()} onClick={send} data-testid="dreaming-answer-send">
          {D.answer}
        </Button>
      </div>
    </div>
  );
}
