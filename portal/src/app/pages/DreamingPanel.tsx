// Dreaming on the Learnings page: one status line, Run now and Preview, the
// questions it asks reviewers first, then past runs folded. Answering a
// question makes a learning to review. Dreaming never decides.
import { useCallback, useEffect, useState } from "react";
import { ApiError, enc, get, hubUrl, post } from "../lib/api";
import { t } from "../i18n/en";
import { Button, Notice } from "../components/ui";
import { Fold } from "../components/Fold";
import { toast } from "../components/toast";
import { when, whenFull, type DreamRun, type DreamStatus } from "../lib/learning";

const D = t.dreaming;
const errText = (e: unknown, fallback: string) => (e instanceof ApiError && e.hasServerMessage ? e.message : fallback);

export function DreamingPanel({ base, onOpenLearning, onOpenInbox }: { base: string; onOpenLearning: (id: number) => void; onOpenInbox?: () => void }) {
  const [status, setStatus] = useState<DreamStatus | null>(null);
  const [runs, setRuns] = useState<DreamRun[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [dry, setDry] = useState<DreamRun | null>(null);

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
  // While a run is going, keep the list current.
  useEffect(() => {
    if (!status?.running && !runs?.some((r) => r.state === "queued" || r.state === "running")) return;
    const timer = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(timer);
  }, [status, runs, load]);

  const run = async (dryRun: boolean) => {
    setBusy(dryRun ? "dry" : "run");
    try {
      const out = await post<DreamRun>(hubUrl(base, "/api/dreaming/run"), { dry_run: dryRun });
      if (dryRun) setDry(out);
      await load();
    } catch (e) {
      toast(errText(e, t.learning.unknownOutcome), "error");
    } finally {
      setBusy(null);
    }
  };
  const cancel = async (id: number) => {
    try {
      await post(hubUrl(base, `/api/dreaming/runs/${id}/cancel`), {});
      await load();
    } catch (e) {
      toast(errText(e, t.learning.unknownOutcome), "error");
    }
  };

  if (error) return <Notice tone="error">{error}</Notice>;
  if (!status || !runs) return <p className="text-mute">{t.learning.loading}</p>;
  // Only questions still waiting: an answered one has become a learning.
  const questions = new Map<string, string>((status.questions ?? []).map((q) => [q.topic, q.question]));
  // A run can be in progress while the schedule is off (Run now): say both, so "Off" and "Running" agree.
  const going = status.running ?? runs.find((r) => r.state === "queued" || r.state === "running");
  const state = [
    status.on ? D.on : D.off,
    status.on ? D.schedule(status.schedule) : null,
    status.on && status.next_due && !going ? D.next(when(status.next_due)) : null,
    going ? D.inProgress : null,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <div className="flex flex-col gap-4" data-testid="dreaming">
      <section className="flex flex-col gap-1 text-[13px]">
        <p className="m-0 text-[12.5px] text-mute">{D.lede}</p>
        <p className="m-0 text-ink" data-testid="dreaming-state">{state}</p>
        {status.paused_until && <p className="m-0 text-danger">{D.paused(when(status.paused_until))}</p>}
        {going && (
          <p className="hz-quiet-row m-0">
            <span title={whenFull(going.started_at ?? going.created_at)}>{D.runningSince(when(going.started_at ?? going.created_at))}</span>
            <button type="button" className="hz-link-btn" onClick={() => cancel(going.id)} data-testid="dreaming-cancel">
              {D.cancel}
            </button>
          </p>
        )}
        <div className="mt-1 flex gap-2">
          <Button size="sm" variant={status.on || runs.length ? "ghost" : "primary"} loading={busy === "run"} disabled={!!busy || !!going} onClick={() => run(false)} data-testid="dreaming-run">
            {D.runNow}
          </Button>
          <Button size="sm" variant="ghost" loading={busy === "dry"} disabled={!!busy} onClick={() => run(true)} data-testid="dreaming-dry">
            {D.dryRun}
          </Button>
        </div>
        {dry?.summary && (
          <p className="m-0 mt-1 text-[12.5px] text-secondary" data-testid="dreaming-dry-result">
            {D.dryResult(dry.summary.would_make_model_calls ?? 0)}
          </p>
        )}
      </section>

      {questions.size > 0 && (
        <section className="flex flex-col gap-2" data-testid="dreaming-questions">
          <h3 className="m-0 text-[14px] font-medium text-ink">{D.questions}</h3>
          {[...questions.entries()].map(([topic, question]) => (
            <Question key={topic} base={base} topic={topic} question={question} onAnswered={(id) => (load(), id && onOpenLearning(id))} />
          ))}
        </section>
      )}

      {status.waiting_proposals > 0 && (
        <button type="button" className="hz-link-btn" onClick={onOpenInbox} data-testid="dreaming-waiting">
          {D.waiting(status.waiting_proposals)}
        </button>
      )}

      <Fold title={D.runs} testid="dreaming-runs" meta={runs.length ? String(runs.length) : undefined}>
        {runs.length === 0 ? (
          <p className="m-0 text-[13px] text-mute">{D.noRuns}</p>
        ) : (
          <ul className="m-0 flex list-none flex-col p-0">
            {runs.map((r) => {
              const n = r.summary?.proposed?.length ?? 0;
              return (
                <li key={r.id} className="flex flex-col gap-1 border-b border-line py-2 text-[13px] last:border-0" data-testid="dreaming-run-row">
                  <div className="flex flex-wrap items-center gap-x-2">
                    <span className="text-ink" title={whenFull(r.finished_at ?? r.created_at)}>
                      {when(r.finished_at ?? r.created_at)}
                    </span>
                    <span className="text-secondary">· {n > 0 ? D.proposed(n) : (r.summary?.result && D.results[r.summary.result]) || D.states[r.state] || D.states.done}</span>
                  </div>
                  {r.problem && <p className="m-0 text-[12.5px] text-danger">{r.problem}</p>}
                  {(r.summary?.proposed ?? []).map((p) => (
                    <button key={p.learning_id} type="button" className="hz-link-btn" onClick={() => onOpenLearning(p.learning_id)}>
                      {p.title || p.topic || t.learning.cardTitle(p.learning_id)}
                    </button>
                  ))}
                  {(r.summary?.progress ?? []).length > 0 && (
                    <details className="text-[12.5px] text-mute">
                      <summary className="cursor-pointer">{D.progress}</summary>
                      <ul className="m-0 pl-5">
                        {r.summary!.progress!.map((p) => (
                          <li key={p}>{p}</li>
                        ))}
                      </ul>
                    </details>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </Fold>
    </div>
  );
}
function Question({ base, topic, question, onAnswered }: { base: string; topic: string; question: string; onAnswered: (learningId: number | null) => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async () => {
    setBusy(true);
    try {
      const out = await post<{ learning_id?: number }>(hubUrl(base, `/api/dreaming/questions/${enc(topic)}`), { text });
      toast(D.answered);
      onAnswered(out.learning_id ?? null);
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
