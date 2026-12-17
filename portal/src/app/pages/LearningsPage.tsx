// Settings > Learnings: what the team taught this agent. Reviewers land on
// To review. Each learning reads as a summary line with Now and After, then
// Approve or Reject. Settings sit folded at the bottom, for admins only. The
// same API as `hubzoid learnings` and `hubzoid dreaming`.
import { useCallback, useEffect, useState } from "react";
import { enc, get, hubUrl, post, put } from "../lib/api";
import { t } from "../i18n/en";
import { Button, Notice, cx } from "../components/ui";
import { Select } from "../components/Select";
import { Fold } from "../components/Fold";
import { toast } from "../components/toast";
import { ChangeView, LearningDecide, errText, learningStatus, useLearning, useLearningUndo } from "../chat/LearningChange";
import { MarkdownBlock } from "../chat/Markdown";
import { useAgentChoice } from "./MemoryPage";
import { DreamingPanel } from "./DreamingPanel";
import { clip, flagText, shortName, when, whenAt, whenFull, type HistoryRow, type InboxItem, type Learning, type LearningSettings, type Publish, type TryResult } from "../lib/learning";

const L = t.learning;
const TABS = ["inbox", "all", "dreamingRuns"] as const;
const FILTERS = ["all", "pending", "approved", "mine", "dreaming"] as const;
type Tab = (typeof TABS)[number] | "history";
type Filter = (typeof FILTERS)[number];
const HERE = "/settings#/me/learnings";

type Route = { id: number | null; tab: Tab | null; filter: Filter | null };

/** Reads ?id, ?tab and ?filter. Old tab names still land somewhere sensible. */
function fromHash(): Route {
  const q = new URLSearchParams(location.hash.split("?")[1] ?? "");
  const id = q.get("id");
  const raw = q.get("tab");
  const old: Record<string, Filter> = { pending: "pending", approved: "approved", dreaming: "dreaming", mine: "mine" };
  const tab: Tab | null = raw && (TABS as readonly string[]).includes(raw) ? (raw as Tab) : raw === "history" ? "history" : raw && old[raw] ? "all" : null;
  const f = q.get("filter") ?? (raw ? old[raw] : null);
  return { id: id && /^\d+$/.test(id) ? Number(id) : null, tab, filter: f && (FILTERS as readonly string[]).includes(f) ? (f as Filter) : null };
}

export default function LearningsPage() {
  const { agent, base, picker } = useAgentChoice();
  const [settings, setSettings] = useState<LearningSettings | null>(null);
  const [list, setList] = useState<{ items: Learning[]; can_review: boolean; can_suggest: boolean; on: boolean } | null>(null);
  const [inbox, setInbox] = useState<InboxItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [route, setRoute] = useState(fromHash);
  const [tab, setTab] = useState<Tab>(route.tab ?? "inbox");
  const [filter, setFilter] = useState<Filter>(route.filter ?? "all");

  useEffect(() => {
    const on = () => setRoute(fromHash());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  useEffect(() => {
    if (route.tab) setTab(route.tab);
    if (route.filter) setFilter(route.filter);
  }, [route.tab, route.filter]);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [s, l, i] = await Promise.all([
        get<LearningSettings>(hubUrl(base, "/api/learning/settings")),
        get<{ items: Learning[]; can_review: boolean; can_suggest: boolean; on: boolean }>(hubUrl(base, "/api/learnings")),
        get<{ items: InboxItem[] }>(hubUrl(base, "/api/learnings/inbox")),
      ]);
      setSettings(s);
      setList(l);
      setInbox(i.items);
    } catch (e) {
      setError(errText(e, L.loadFailed));
    }
  }, [base]);
  useEffect(() => {
    // Another agent's learnings never stay on screen while the next one loads.
    setSettings(null);
    setList(null);
    setInbox(null);
    void load();
  }, [load]);

  const show = (id: number | null, next?: Tab, f?: Filter) => {
    const t2 = next ?? tab;
    const f2 = f ?? filter;
    history.replaceState(null, "", `${HERE}?${id ? `id=${id}&` : ""}tab=${t2}${t2 === "all" && f2 !== "all" ? `&filter=${f2}` : ""}`);
    setRoute({ id, tab: t2, filter: f2 });
  };

  const reviewer = !!list?.can_review;
  const current: Tab = !reviewer ? "all" : tab;
  const rows = (list?.items ?? []).filter((c) =>
    !reviewer ? c.mine
      : filter === "pending" ? c.status === "pending"
        : filter === "approved" ? c.status === "approved"
          : filter === "dreaming" ? c.source === "dreaming"
            : filter === "mine" ? c.mine
              : true,
  );
  const dreamingOn = settings?.switches.find((s) => s.key === "dreaming")?.on;
  const nudge = settings?.can_change && !dreamingOn ? settings.dreaming_nudge : null;

  return (
    <div className="flex flex-col gap-4" data-testid="learnings">
      {picker}
      {error && <Notice tone="error">{error}</Notice>}
      {!list && !error && <p className="text-mute">{L.loading}</p>}
      {list && !list.on && <p className="m-0 text-[13px] text-mute">{L.off}</p>}
      {nudge && !route.id && <DreamingNudge base={base} text={nudge.text} onDone={load} />}
      {route.id ? (
        <LearningDetail base={base} id={route.id} onBack={() => (show(null), void load())} />
      ) : (
        list && (
          <>
            {reviewer ? (
              <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label={L.title}>
                {TABS.map((k) => (
                  <button key={k} type="button" aria-pressed={current === k} className="hz-chip" onClick={() => (setTab(k), show(null, k))} data-testid={`learnings-tab-${k}`}>
                    {L.tabs[k]}
                    {k === "inbox" && inbox && inbox.length > 0 ? ` (${inbox.length})` : ""}
                  </button>
                ))}
                {current === "all" && (
                  <label className="ml-auto flex items-center gap-2 text-[13px] text-mute">
                    {L.filterLabel}
                    <Select className="!w-auto" aria-label={L.filterLabel} value={filter} data-testid="learnings-filter"
                      onValueChange={(v) => {
                        setFilter(v as Filter);
                        show(null, "all", v as Filter);
                      }}
                      options={FILTERS.map((f) => ({ value: f, label: L.filter[f] }))} />
                  </label>
                )}
              </div>
            ) : (
              <h3 className="m-0 text-[14px] font-medium text-ink">{L.mineTitle}</h3>
            )}
            {current === "inbox" ? (
              <InboxList items={inbox ?? []} hub={agent?.hub} onOpen={(id) => show(id)} />
            ) : current === "history" ? (
              <HistoryList base={base} items={list.items} onBack={() => (setTab("all"), show(null, "all"))} onOpen={(id) => show(id)} />
            ) : current === "dreamingRuns" ? (
              <DreamingPanel base={base} onOpenLearning={(id) => show(id)} onOpenInbox={() => (setTab("inbox"), show(null, "inbox"))} />
            ) : rows.length === 0 ? (
              <p className="m-0 text-mute">{L.empty}</p>
            ) : (
              <ul className="m-0 flex list-none flex-col p-0" data-testid="learning-list">
                {rows.map((c) => (
                  <li key={c.id} className="border-b border-line last:border-0">
                    <LearningRow c={c} onOpen={() => show(c.id)} />
                  </li>
                ))}
              </ul>
            )}
            {current === "all" && reviewer && (
              <button type="button" className="hz-link-btn" onClick={() => (setTab("history"), show(null, "history"))} data-testid="learnings-history">
                {L.history}
              </button>
            )}
            {list.on && list.can_suggest && current !== "history" && current !== "dreamingRuns" && <SuggestForm base={base} onDone={load} />}
          </>
        )
      )}
      {settings?.can_change && !route.id && <SettingsFold base={base} settings={settings} onChange={load} />}
    </div>
  );
}

const who = (c: Learning) => (c.source === "dreaming" ? L.source.dreaming : shortName(c.proposed_by));

/** One line under the title, each fact once: "Waiting for review · Ana · today",
 *  or once decided "Approved by Rev · today · from Ana". */
function rowMeta(c: Learning): string {
  if (c.status !== "pending" && c.decided_by) return `${learningStatus(c)} · ${L.fromWho(who(c))}`;
  return `${c.status === "pending" ? L.status.pending : learningStatus(c)} · ${who(c)} · ${when(c.created_at)}`;
}

/** The title to show: without a "Retire: " / "Edit: " prefix, which becomes a tag. */
const labelOf = (c: Learning) => c.label || c.title || L.cardTitle(c.id);

/** A small tag for a change to another learning (stop using it, edit it). */
function ChangeTag({ c }: { c: Learning }) {
  if (!c.change) return null;
  return (
    <span className="hz-tag is-quiet" data-testid="learning-change-tag">
      {L.change[c.change]}
    </span>
  );
}

function LearningRow({ c, onOpen }: { c: Learning; onOpen: () => void }) {
  const label = labelOf(c);
  return (
    <button type="button" className="hz-learn-row" onClick={onOpen} data-testid="learning-row">
      <span className="flex items-center gap-1.5 text-[13.5px] text-ink">
        <ChangeTag c={c} />
        <span title={label}>{clip(label)}</span>
      </span>
      <span className="hz-learn-meta" title={whenFull(c.created_at)}>
        {rowMeta(c)}
        {c.flags.length > 0 && c.status === "pending" ? <span className="text-danger"> · {L.flags}</span> : null}
      </span>
    </button>
  );
}

function InboxList({ items, hub, onOpen }: { items: InboxItem[]; hub?: string; onOpen: (id: number) => void }) {
  if (items.length === 0) return <p className="m-0 text-mute" data-testid="inbox-empty">{L.inboxEmpty}</p>;
  return (
    <ul className="m-0 flex list-none flex-col p-0" data-testid="inbox-list">
      {items.map((c) =>
        c.type === "learning" ? (
          <li key={`l${c.id}`} className="border-b border-line last:border-0">
            <LearningRow c={c} onOpen={() => onOpen(c.id)} />
          </li>
        ) : (
          <li key={`h${c.id}`} className="border-b border-line last:border-0">
            <a className="hz-learn-row" href={hub ? `/settings#/agents/${enc(hub)}/changes?id=${c.id}` : `/settings#/me/proposals?id=${c.id}`} data-testid="inbox-hub-change">
              <span className="text-[13.5px] text-ink">{c.title}</span>
              <span className="hz-learn-meta">
                {L.hubChange(c.id)} · {shortName(c.proposed_by)} · {when(c.created_at)}
              </span>
            </a>
          </li>
        ),
      )}
    </ul>
  );
}

/** The owner's one quiet nudge: enough corrections came in to make Dreaming worth it. */
function DreamingNudge({ base, text, onDone }: { base: string; text: string; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const on = async () => {
    setBusy(true);
    try {
      await put(hubUrl(base, "/api/learning/settings"), { key: "dreaming", on: true });
      onDone();
    } catch (e) {
      toast(errText(e, L.switchFailed), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <p className="hz-quiet-row m-0" data-testid="dreaming-nudge">
      <span>{text}</span>
      <span className="text-mute">{L.nudgeHint}</span>
      <button type="button" className="hz-link-btn" disabled={busy} onClick={on} data-testid="dreaming-nudge-on">
        {L.nudgeTurnOn}
      </button>
    </p>
  );
}

/** The six settings, folded at the bottom. Only an admin sees them. */
function SettingsFold({ base, settings, onChange }: { base: string; settings: LearningSettings; onChange: () => void }) {
  const [busy, setBusy] = useState<string | null>(null);
  const flip = async (key: string, on: boolean) => {
    setBusy(key);
    try {
      await put(hubUrl(base, "/api/learning/settings"), { key, on });
      onChange();
    } catch (e) {
      toast(errText(e, L.switchFailed), "error");
    } finally {
      setBusy(null);
    }
  };
  return (
    <Fold title={L.switchesTitle} testid="learning-switches">
      <div>
        {settings.switches.map((s) => (
          <div key={s.key} className="hz-switch-row" data-testid={`switch-${s.key}`}>
            <div className="min-w-0">
              <div className="text-[13.5px] text-ink">{s.label}</div>
              <div className="text-[12.5px] text-mute">{s.help}</div>
              {s.key === "publishing" && s.on && <PublishLine base={base} publish={settings.publish} />}
            </div>
            <button type="button" role="switch" aria-checked={s.on} aria-label={s.label} className="hz-switch-btn"
              disabled={busy === s.key} onClick={() => flip(s.key, !s.on)} data-testid={`switch-${s.key}-toggle`}>
              <span className={cx("hz-switch", s.on && "is-on")} aria-hidden />
            </button>
          </div>
        ))}
      </div>
    </Fold>
  );
}

/** "3 not saved to files yet", only when there is something to say: what is
 *  waiting, whether it is out for review, or that the last try did not go through.
 *  Retry only after a try that failed, "Check again" while out for review. With no
 *  Git folder the learnings are kept in the agent: said once, with no button.
 *  Plain words only here: the reason and the link are for whoever runs the hub
 *  (`hubzoid learning status`). */
function PublishLine({ base, publish }: { base: string; publish: Publish }) {
  const [busy, setBusy] = useState(false);
  const [state, setState] = useState(publish);
  useEffect(() => setState(publish), [publish]);
  if (!state.waiting) return null;
  const run = async () => {
    setBusy(true);
    try {
      const out = await post<{ state?: string }>(hubUrl(base, "/api/learnings/publish"), {});
      const next = await get<Publish>(hubUrl(base, "/api/learnings/publish"));
      setState(next);
      // Say what happened, not "saved" every time.
      if (out.state === "blocked" || out.state === "failed") toast(L.publishStuck, "error");
      else if (next.waiting_for_merge) toast(L.publishSent);
      else if (out.state === "nothing") toast(L.publishNothing);
      else toast(L.publishDone);
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  if (state.kept || state.mode === "none")
    return (
      <p className="hz-quiet-row m-0 mt-1" data-testid="learning-publish">
        <span>{L.publishKept(state.waiting)}</span>
      </p>
    );
  const last = state.last;
  // An older server has no `stuck`: read it from the last try.
  const stuck = state.stuck ?? (!!last && (last.state === "blocked" || last.state === "failed"));
  const merge = !!state.waiting_for_merge && !stuck;
  return (
    <>
      <p className="hz-quiet-row m-0 mt-1" data-testid="learning-publish">
        <span>{merge ? L.publishMerge(state.waiting) : L.publishWaiting(state.waiting)}</span>
        {/* Something waits, so a person can always ask again: Retry after a
            failed try, Check again otherwise (a review, or a folder that did not follow). */}
        <button type="button" className="hz-link-btn" disabled={busy} onClick={run} data-testid="learning-publish-now">
          {stuck ? L.publishNow : L.publishCheck}
        </button>
      </p>
      {stuck && <p className="hz-quiet-row m-0" data-testid="learning-publish-problem">{L.publishStuck}</p>}
    </>
  );
}

function SuggestForm({ base, onDone }: { base: string; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [more, setMore] = useState(false);
  const [f, setF] = useState({ title: "", text: "", file: "", replace: "" });
  const [busy, setBusy] = useState(false);
  const send = async () => {
    setBusy(true);
    try {
      await post(hubUrl(base, "/api/learnings"), {
        title: f.title, text: f.text, file: f.file || undefined, topic: f.file ? undefined : f.title, replace: f.replace || undefined,
      });
      toast(L.suggested);
      setF({ title: "", text: "", file: "", replace: "" });
      setOpen(false);
      onDone();
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  if (!open)
    return (
      <Button size="sm" variant="ghost" className="self-start" onClick={() => setOpen(true)} data-testid="learning-suggest-open">
        {L.suggest}
      </Button>
    );
  return (
    <div className="flex flex-col gap-2" data-testid="learning-suggest">
      <input className="hz-input text-[13.5px]" placeholder={L.suggestTitle} value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} aria-label={L.suggestTitle} data-testid="suggest-title" />
      <textarea className="hz-input min-h-[96px] text-[13.5px]" maxLength={2000} placeholder={L.suggestText} value={f.text} onChange={(e) => setF({ ...f, text: e.target.value })} aria-label={L.suggestText} data-testid="suggest-text" />
      {more ? (
        <>
          <input className="hz-input font-mono text-[12.5px]" placeholder={L.suggestFile} value={f.file} onChange={(e) => setF({ ...f, file: e.target.value })} aria-label={L.suggestFile} data-testid="suggest-file" />
          {f.file && (
            <textarea className="hz-input min-h-[48px] text-[13px]" placeholder={L.suggestReplace} value={f.replace} onChange={(e) => setF({ ...f, replace: e.target.value })} aria-label={L.suggestReplace} data-testid="suggest-replace" />
          )}
        </>
      ) : (
        <button type="button" className="hz-link-btn" onClick={() => setMore(true)} data-testid="suggest-more">
          {L.suggestMore}
        </button>
      )}
      <div className="flex gap-2">
        <Button size="sm" variant="primary" loading={busy} disabled={!f.title.trim() || !f.text.trim()} onClick={send} data-testid="suggest-send">
          {L.suggestSend}
        </Button>
        <Button size="sm" variant="ghost" onClick={() => setOpen(false)}>
          {t.memory.cancel}
        </Button>
      </div>
    </div>
  );
}

function LearningDetail({ base, id, onBack }: { base: string; id: number; onBack: () => void }) {
  const { item, setItem, error, load, url } = useLearning(base, id);
  const undo = useLearningUndo(item, url, setItem);
  const [busy, setBusy] = useState(false);
  const retire = async () => {
    setBusy(true);
    try {
      setItem(await post<Learning>(`${url}/change`, { action: "retire" }));
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  const pending = item?.status === "pending";
  const worse = item?.eval_check?.summary?.worse ?? 0;
  return (
    <div className="flex flex-col gap-3" data-testid="learning-detail">
      <button type="button" className="self-start text-[13px] text-secondary hover:text-ink" onClick={onBack} data-testid="learning-back">
        ← {L.back}
      </button>
      {error && <Notice tone="error">{error}</Notice>}
      {item && (
        <>
          <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
            <h3 className="m-0 flex items-center gap-1.5 text-[15px] font-medium text-ink">
              <ChangeTag c={item} />
              <span>{labelOf(item)}</span>
            </h3>
            <span className="text-[13px] text-secondary" data-testid="learning-status">
              {pending ? L.status.pending : learningStatus(item)}
            </span>
          </div>
          <p className="hz-learn-meta m-0" title={whenFull(item.created_at)}>
            {who(item)} · {when(item.created_at)}
            {item.conversation_id && (
              <>
                {" · "}
                <a href={`/c/${item.conversation_id}`}>{t.memory.fromChat}</a>
              </>
            )}
          </p>
          {item.why && (
            <p className="m-0 text-[13px] text-secondary">
              <span className="text-mute">{L.why}: </span>
              {item.why}
            </p>
          )}
          {item.note && !pending && (
            <p className="m-0 text-[13px] text-secondary" data-testid="learning-reason">
              {item.note}
            </p>
          )}
          {item.flags.length > 0 && pending && <Notice tone="warning">{`${L.flags}: ${flagText(item.flags)}`}</Notice>}
          <ChangeView base={base} item={item} />
          {worse > 0 && (
            <p className="m-0 text-[13px] text-danger" data-testid="learning-eval-worse">
              {L.checkWorse(worse)}
            </p>
          )}
          {pending && item.can_review && <TryIt url={url} />}
          {pending && item.can_review && <LearningDecide item={item} url={url} onDone={setItem} onStale={() => void load()} />}
          {pending && !item.can_review && <p className="m-0 text-[12.5px] text-mute">{L.level[item.level] ?? L.level.knowledge}</p>}
          <div className="flex flex-wrap gap-2">
            {pending && item.mine && (
              <Button size="sm" variant="ghost" loading={undo.busy} onClick={undo.run} data-testid="learning-undo">
                {L.withdraw}
              </Button>
            )}
            {item.status === "approved" && item.can_review && (
              <Button size="sm" variant="ghost" loading={busy} onClick={retire} data-testid="learning-retire">
                {L.retire}
              </Button>
            )}
          </div>
          {undo.failure && <p className="m-0 text-[12.5px] text-danger">{undo.failure}</p>}
        </>
      )}
    </div>
  );
}

/** Ask one question with the change applied. Nothing is saved. */
function TryIt({ url }: { url: string }) {
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const [out, setOut] = useState<TryResult | null>(null);
  const ask = async () => {
    setBusy(true);
    try {
      setOut(await post<TryResult>(`${url}/try`, { question: q }));
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <Fold title={L.tryIt} testid="learning-try">
      <div className="flex gap-2">
        <input className="hz-input flex-1 text-[13.5px]" value={q} placeholder={L.tryQuestion} onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && q.trim() && void ask()} aria-label={L.tryQuestion} data-testid="learning-try-q" />
        <Button size="sm" loading={busy} disabled={!q.trim()} onClick={ask} data-testid="learning-try-ask">
          {L.tryAsk}
        </Button>
      </div>
      {out && (
        <div className="flex flex-col gap-1" data-testid="learning-try-answer">
          <p className="m-0 text-[12px] text-mute">{L.tryAnswer}</p>
          <MarkdownBlock text={out.answer} className="rounded-[8px] bg-[var(--hz-hover)] p-3 text-[13.5px] text-ink" />
          <p className="m-0 text-[12px] text-mute">{L.tryNote}</p>
        </div>
      )}
    </Fold>
  );
}

/** Hubzoid's own work reads as "Hubzoid", a person by their short name. */
const historyActor = (actor: string) => (!actor || actor === "hubzoid" ? "Hubzoid" : shortName(actor));

/** The action in words. An offer says what was offered. */
function historyAction(r: HistoryRow): string {
  if (r.action === "offer_made") return r.detail?.target === "me" ? L.offeredMe : L.offeredTeam;
  return L.actions[r.action] ?? L.actions.other;
}

function HistoryList({ base, items, onBack, onOpen }: { base: string; items: Learning[]; onBack: () => void; onOpen: (id: number) => void }) {
  const [rows, setRows] = useState<HistoryRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    get<{ items: HistoryRow[] }>(hubUrl(base, "/api/learnings/history")).then((r) => setRows(r.items), (e) => setError(errText(e, L.loadFailed)));
  }, [base]);
  const title = (id: string | null) => {
    const c = id ? items.find((x) => String(x.id) === id) : undefined;
    return c ? labelOf(c) : undefined;
  };
  return (
    <div className="flex flex-col gap-2" data-testid="learning-history">
      <button type="button" className="self-start text-[13px] text-secondary hover:text-ink" onClick={onBack}>
        ← {L.tabs.all}
      </button>
      <h3 className="m-0 text-[14px] font-medium text-ink">{L.history}</h3>
      {error && <Notice tone="error">{error}</Notice>}
      {!rows && !error && <p className="text-mute">{L.loading}</p>}
      {rows && rows.length === 0 && <p className="m-0 text-mute">{L.historyEmpty}</p>}
      {rows && rows.length > 0 && (
        <ul className="m-0 flex list-none flex-col p-0 text-[12.5px]">
          {rows.map((r) => {
            const name = r.kind === "learning" ? title(r.target) : undefined;
            return (
              <li key={r.id} className="flex flex-wrap gap-x-2 border-b border-line py-1.5 last:border-0" data-testid="history-row">
                <span className="text-mute" title={whenFull(r.at)}>
                  {whenAt(r.at)}
                </span>
                <span className="text-ink">{historyActor(r.actor)}</span>
                <span className={cx(r.refused ? "text-danger" : "text-secondary")}>
                  {historyAction(r)}
                  {r.refused ? ` (${L.refused})` : ""}
                </span>
                {name && r.target && (
                  <button type="button" className="hz-link-btn !p-0" title={name} onClick={() => onOpen(Number(r.target))}>
                    {clip(name, 70)}
                  </button>
                )}
                {r.kind === "hub_change" && r.title && <span className="text-ink" data-testid="history-change">{L.agentChange(r.title)}</span>}
              </li>
            );
          })}
        </ul>
      )}
      <Button size="sm" variant="ghost" className="self-start" onClick={() => window.open(hubUrl(base, "/api/learnings/history/export"), "_blank")} data-testid="history-export">
        {L.historyExport}
      </Button>
    </div>
  );
}
