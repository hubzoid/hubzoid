// Settings > Learnings: what the team taught this agent, built like the
// Agents list: a find box, filter tabs with counts and one row per learning.
// What a reviewer can decide is in To review and nowhere else. To review,
// Dreaming and History are tabs. Settings sit folded at
// the bottom, for admins only. The same API as `hubzoid learnings` and
// `hubzoid dreaming`.
import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { Check, CircleStop, Download, FilePen, FileText, FlaskConical, Pencil, Plus, Search, Settings2, Sparkles, X } from "lucide-react";
import { ApiError, enc, get, hubUrl, post, put } from "../lib/api";
import { t } from "../i18n/en";
import { By, ByAgent, DREAMING_ACTOR } from "../components/By";
import { NamesBase, useNames } from "../lib/people";
import { BackButton, Button, Notice, cx } from "../components/ui";
import { Fold } from "../components/Fold";
import { toast } from "../components/toast";
import { ChangeDiff, ChangeView, LearningDecide, errText, learningStatus, useLearning, useLearningUndo } from "../chat/LearningChange";
import { MarkdownBlock } from "../chat/Markdown";
import { hashQuery, useAgentChoice, useAgentsLoading } from "./MemoryPage";
import { DreamingPanel } from "./DreamingPanel";
import { displayName } from "../lib/format";
import { changedAt, undoOf, flagText, listRows, plainLine, shownStatus, whatChanges, statusTone, waitingOn, decidedOn, when, whenAt, whenFull, type HistoryRow, type InboxItem, type Learning, type LearningSettings, type Publish, type TryResult } from "../lib/learning";

const L = t.learning;
const TABS = ["all", "inbox", "dreamingRuns", "history"] as const;
const FILTERS = ["approved", "pending", "retired", "dreaming", "all"] as const;
type Tab = (typeof TABS)[number];
type Filter = (typeof FILTERS)[number];
const HERE = "/settings#/me/learnings";

type Route = { agent: string | null; id: number | null; tab: Tab | null; filter: Filter | null; run?: number | null; find?: string | null };

/** Reads ?agent, ?id, ?tab, ?filter, ?run (a Dreaming run) and ?find. Old tab and filter names still land somewhere sensible. */
function fromHash(): Route {
  const q = hashQuery();
  const id = q.get("id");
  const raw = q.get("tab");
  const old: Record<string, Filter> = { pending: "pending", approved: "approved", dreaming: "dreaming", mine: "all" };
  const tab: Tab | null = raw === "dreaming" && !q.get("filter") ? "dreamingRuns" : raw && (TABS as readonly string[]).includes(raw) ? (raw as Tab) : raw && old[raw] ? "all" : null;
  const f = q.get("filter") ?? (raw ? old[raw] : null);
  const run = q.get("run");
  return { agent: q.get("agent"), id: id && /^\d+$/.test(id) ? Number(id) : null, run: run && /^\d+$/.test(run) ? Number(run) : null, find: q.get("find"), tab, filter: f && (FILTERS as readonly string[]).includes(f) ? (f as Filter) : f === "mine" ? "all" : null };
}

type List = { items: Learning[]; can_review: boolean; can_suggest: boolean; on: boolean };

/** A learning's number means something only on its own agent, so a link waits for the agents. */
export default function LearningsPage() {
  return useAgentsLoading() ? <p className="text-mute">{L.loading}</p> : <Learnings />;
}

function Learnings() {
  const [route, setRoute] = useState(fromHash);
  const { agent, base, picker, unknown, ref } = useAgentChoice(undefined, route.agent, (id) => (setSuggest(null), show(null, undefined, undefined, id)));
  const agentName = agent ? displayName(agent.name) : L.thisAgent;
  const [settings, setSettings] = useState<LearningSettings | null>(null);
  const [list, setList] = useState<List | null>(null);
  const [inbox, setInbox] = useState<InboxItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const openId = unknown ? null : route.id;
  const [tab, setTab] = useState<Tab>(route.tab ?? "all");
  const [filter, setFilter] = useState<Filter>(route.filter ?? "approved");
  const [find, setFind] = useState("");
  const [suggest, setSuggest] = useState<{ title: string } | null>(null);

  useEffect(() => {
    const on = () => setRoute(fromHash());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  useEffect(() => {
    if (route.tab) setTab(route.tab);
    if (route.filter) setFilter(route.filter);
    if (route.find) setFind(route.find);
  }, [route.tab, route.filter, route.find]);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [s, l, i] = await Promise.all([
        get<LearningSettings>(hubUrl(base, "/api/learning/settings")),
        get<List>(hubUrl(base, "/api/learnings")),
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

  const show = (id: number | null, next?: Tab, f?: Filter, on = ref, run?: number | null) => {
    const t2 = next ?? tab;
    const f2 = f ?? filter;
    history.replaceState(null, "", `${HERE}?${on ? `agent=${enc(on)}&` : ""}${id ? `id=${id}&` : ""}tab=${t2}${t2 === "all" && f2 !== "approved" ? `&filter=${f2}` : ""}${run ? `&run=${run}` : ""}`);
    setRoute({ agent: on ?? null, id, tab: t2, filter: f2, run });
    if (next) setTab(next);
    // Another tab: read the lists again, so counts are current.
    if (next && next !== tab) void load();
  };

  const reviewer = !!list?.can_review;
  const current: Tab = !reviewer && tab !== "all" ? "all" : tab;
  const rows = useMemo(() => listRows(list?.items ?? [], (inbox ?? []).filter((c) => c.type === "learning").map((c) => c.id)), [list, inbox]);
  const counts = useMemo(() => {
    const n: Record<Filter, number> = { approved: 0, pending: 0, retired: 0, dreaming: 0, all: rows.length };
    for (const c of rows) {
      const st = shownStatus(c);
      if (st === "approved") n.approved++;
      if (st === "pending") n.pending++;
      if (st === "retired") n.retired++;
      if (c.source === "dreaming") n.dreaming++;
    }
    return n;
  }, [rows]);
  const q = find.trim().toLowerCase();
  // Find by what the page shows: the full name, as well as the address.
  const nameOf = useNames(base, rows.map((c) => c.proposed_by));
  const shown = rows.filter((c) =>
    (filter === "all" || (filter === "dreaming" ? c.source === "dreaming" : shownStatus(c) === filter))
    && (!q || `${labelOf(c)} ${c.new_text ?? ""} ${c.path} ${c.proposed_by} ${nameOf(c.proposed_by)}`.toLowerCase().includes(q)),
  );
  const dreamingOn = settings?.switches.find((s) => s.key === "dreaming")?.on;
  const nudge = settings?.can_change && !dreamingOn ? settings.dreaming_nudge : null;
  const canSuggest = !!list?.on && !!list?.can_suggest;
  const openSuggest = (title = "") => {
    setSuggest({ title });
    if (current !== "all") show(null, "all", "approved");
  };

  return (
    <ByAgent.Provider value={ref}>
    <NamesBase.Provider value={base}>
    <div className="hz-learnings flex flex-col gap-4" data-testid="learnings">
      <div className="flex flex-wrap items-center gap-3">
        {picker}
        {canSuggest && !openId && (
          <Button size="sm" variant="primary" onClick={() => openSuggest()} data-testid="learning-suggest-open">
            + {L.suggest}
          </Button>
        )}
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      {!list && !error && <p className="text-mute">{L.loading}</p>}
      {list && !list.on && <p className="m-0 text-[13px] text-mute">{L.off}</p>}
      {nudge && !openId && current === "all" && <DreamingNudge base={base} text={nudge.text} onDone={load} />}
      {list && reviewer && (
        <div className="hz-learn-tabs" role="tablist" aria-label={L.title}>
          {TABS.map((k) => (
            <button key={k} type="button" role="tab" aria-selected={current === k} onClick={() => show(null, k)} data-testid={`learnings-tab-${k}`}>
              {L.tabs[k]}
              {k === "inbox" && inbox && inbox.length > 0 ? <span className="hz-learn-count">{inbox.length}</span> : null}
            </button>
          ))}
        </div>
      )}
      {openId ? (
        <LearningDetail key={`${base}:${openId}`} base={base} id={openId} items={list?.items ?? []} canSuggest={canSuggest} agentName={agentName} back={L.backTo[current]}
          onOpen={(id) => show(id)} onBack={() => (show(null), void load())} onChanged={() => void load()} />
      ) : (
        list && (
          <>
            {suggest && current === "all" && (
              <SuggestForm key={suggest.title} base={base} initialTitle={suggest.title} onClose={() => setSuggest(null)} onDone={() => (setSuggest(null), void load())} />
            )}
            {current === "inbox" ? (
              <InboxList items={inbox ?? []} hub={agent?.hub} onOpen={(id) => show(id)} />
            ) : current === "history" ? (
              <HistoryList base={base} items={list.items} onOpen={(id) => show(id)} onOpenRun={(run) => show(null, "dreamingRuns", undefined, undefined, run)} />
            ) : current === "dreamingRuns" ? (
              <DreamingPanel key={base} base={base} agent={ref} agentName={agentName} canChange={!!settings?.can_change} onChanged={load}
                openRun={route.run ?? null} onOpenRun={(run) => show(null, "dreamingRuns", undefined, undefined, run)}
                onOpenLearning={(id) => show(id)} onOpenInbox={() => show(null, "inbox")} onSuggest={canSuggest ? openSuggest : undefined} />
            ) : (
              <>
                <div className="hz-agents-bar !mb-0">
                  <label className="hz-set-find hz-agents-find">
                    <Search size={14} aria-hidden className="text-mute" />
                    <input aria-label={L.find} placeholder={L.find} value={find} onChange={(e) => setFind(e.target.value)} data-testid="learnings-find" />
                  </label>
                  <div className="hz-agents-filters" role="group" aria-label={L.filterLabel}>
                    {FILTERS.filter((k) => k === "approved" || k === "all" || counts[k] > 0 || filter === k).map((k) => (
                      <button key={k} type="button" aria-pressed={filter === k} onClick={() => (setFilter(k), show(null, "all", k))} data-testid={`learnings-filter-${k}`}>
                        {L.filter[k]} <span>{counts[k]}</span>
                      </button>
                    ))}
                  </div>
                </div>
                {shown.length === 0 ? (
                  <div className="hz-inbox-none" data-testid="learnings-empty">
                    <strong>{q ? L.noMatch(find.trim()) : L.noneHere}</strong>
                  </div>
                ) : (
                  <div className="hz-learn-list" role="table" aria-label={L.title} data-testid="learning-list">
                    <div className="hz-learn-grid is-head" role="row">
                      <span role="columnheader">{L.cols.learning}</span>
                      <span role="columnheader">{L.cols.by}</span>
                      <span role="columnheader">{L.cols.status}</span>
                    </div>
                    {shown.map((c) => (
                      <LearningListRow key={c.id} c={c} onOpen={show} />
                    ))}
                  </div>
                )}
              </>
            )}
          </>
        )
      )}
      {settings?.can_change && !openId && !route.run && <SettingsFold base={base} settings={settings} onChange={load} />}
    </div>
    </NamesBase.Provider>
    </ByAgent.Provider>
  );
}


/** The title to show: short and plain, without a "Retire: " / "Edit: " prefix, which becomes a tag. */
const labelOf = (c: Learning) => c.label || c.title || L.cardTitle(c.id);

/** The first line of the text, plain, for under the title. */
const previewOf = (c: Learning) => {
  const title = labelOf(c).replace(/…$/, "").toLowerCase();
  const line = plainLine((c.new_text ?? c.find_text ?? "").split("\n").filter((ln) => !/^\s*#{1,6}\s/.test(ln)).join("\n"));
  const rest = line.replace(new RegExp(`^${title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\s*`, "i"), "");
  // A title that is the start of a sentence: the whole sentence, not its tail.
  return /^[a-z]/.test(rest) ? line : rest;
};

/** A coloured dot and the status word. */
export function StatusDot({ status, label }: { status: string; label?: string }) {
  return (
    <span className={cx("hz-status", `is-${statusTone(status)}`)} data-testid="learning-status-word">
      <i aria-hidden />
      {label ?? L.status[status] ?? status}
    </span>
  );
}

const KINDS = { new: Plus, edit: Pencil, retire: CircleStop, agent: FilePen } as const;

/** What kind of change this is, by colour, icon and word: a new learning, an
 *  edit, a stop, or a change to the agent itself. */
function KindBadge({ kind, label }: { kind: keyof typeof KINDS; label?: string }) {
  const Icon = KINDS[kind];
  return (
    <span className={cx("hz-kind", `is-${kind}`)} data-testid="learning-change-tag">
      <Icon size={13} strokeWidth={2.25} aria-hidden />
      {label ?? (kind === "edit" || kind === "retire" ? L.change[kind] : L.newTag)}
    </span>
  );
}

/** The badge of a change to another learning (stop using it, edit it). */
const ChangeTag = ({ c }: { c: Learning }) => (c.change ? <KindBadge kind={c.change} /> : null);

/** "Suggested by" (or who asked for the edit or stop), and when. */
function ByLine({ c }: { c: Learning }) {
  return (
    <p className="hz-byline m-0" title={whenFull(c.created_at)}>
      {L.by[c.change ?? "new"]} <By actor={c.source === "dreaming" ? DREAMING_ACTOR : c.proposed_by} run={c.dream_run} /> <span>{when(c.created_at)}</span>
    </p>
  );
}

/** The file a learning is in, by its real path. */
function FilePath({ path, note }: { path: string; note?: string }) {
  return (
    <span className="hz-learn-file">
      <FileText size={12} aria-hidden />
      <span>{path}</span>
      {note && <em>{note}</em>}
    </span>
  );
}

/** One row: title and a preview line, who suggested it, its status and when it changed. */
function LearningListRow({ c, onOpen }: { c: Learning; onOpen: (id: number) => void }) {
  const label = labelOf(c);
  const changed = changedAt(c);
  return (
    <div className="hz-learn-item" role="row" data-testid="learning-row" data-status={shownStatus(c)}>
      <div className="hz-learn-grid">
        <button type="button" className="hz-learn-link" aria-label={label} onClick={() => onOpen(c.id)} />
        <span role="cell" className="min-w-0">
          <span className="hz-learn-title">
            <ChangeTag c={c} />
            <span title={label}>{label}</span>
          </span>
          <span className="hz-learn-preview" title={previewOf(c)}>
            {previewOf(c)}
          </span>
          <FilePath path={c.path} />
        </span>
        <span role="cell" className="hz-learn-who">
          <By actor={c.source === "dreaming" ? DREAMING_ACTOR : c.proposed_by} run={c.dream_run} />
          {c.conversation_id && c.source !== "dreaming" && <span className="text-mute">{L.fromChat}</span>}
        </span>
        <span role="cell" className="hz-learn-who" title={whenFull(changed)}>
          <StatusDot status={shownStatus(c)} />
          <span className="text-mute">
            {when(changed)}
            {c.flags.length > 0 && c.status === "pending" ? <span className="text-danger"> · {L.flags}</span> : null}
          </span>
        </span>
      </div>
    </div>
  );
}

/** Everything that waits for this reviewer, in one place. Each row says what
 *  kind of change it is, what it says and why, with Review and Reject. */
function InboxList({ items, hub, onOpen }: { items: InboxItem[]; hub?: string; onOpen: (id: number) => void }) {
  if (items.length === 0) {
    return (
      <div className="hz-inbox-none" data-testid="inbox-empty">
        <strong>{L.inboxEmpty}</strong>
      </div>
    );
  }
  return (
    <ul className="hz-review-list" data-testid="inbox-list">
      {items.map((c) =>
        c.type === "learning" ? (
          <InboxRow key={`l${c.id}`} c={c} onOpen={() => onOpen(c.id)} />
        ) : (
          <li key={`h${c.id}`} className="hz-review-row">
            <KindBadge kind="agent" label={L.hubChange(c.id)} />
            <div className="hz-review-main">
              <p className="hz-review-title">{c.title}</p>
              <p className="hz-byline m-0" title={whenFull(c.created_at)}>
                {L.by.agent} <By actor={c.proposed_by} /> <span>{when(c.created_at)}</span>
              </p>
            </div>
            <div className="hz-review-acts">
              <a className="hz-btn hz-btn-primary" aria-label={L.viewDetailsNamed(c.title)} data-testid="inbox-hub-change"
                href={hub ? `/settings#/agents/${enc(hub)}/changes?id=${c.id}` : `/settings#/me/proposals?id=${c.id}`}>
                {L.viewDetails}
              </a>
            </div>
          </li>
        ),
      )}
    </ul>
  );
}

function InboxRow({ c, onOpen }: { c: Learning; onOpen: () => void }) {
  const label = labelOf(c);
  const what = whatChanges(c.changes?.rows, c.changes?.path ?? c.path, c.changes?.file);
  return (
    <li className="hz-review-row" data-testid="inbox-row">
      <KindBadge kind={c.change ?? "new"} />
      <div className="hz-review-main">
        <p className="hz-review-title">{label}</p>
        <ByLine c={c} />
        <p className="hz-review-what" title={c.changes?.path ?? c.path} data-testid="inbox-what">
          <FileText size={13} aria-hidden />
          <span>{what || c.path}</span>
        </p>
        {c.why && (
          <p className="hz-review-why">
            <span className="text-mute">{L.why}: </span>{c.why}
          </p>
        )}
        {/* Outside the clamped reason, so a long reason never hides it. */}
        {c.flags.length > 0 && <p className="hz-review-flag text-danger">{L.flags}</p>}
      </div>
      <div className="hz-review-acts">
        <Button variant="primary" onClick={onOpen} aria-label={L.viewDetailsNamed(label)} data-testid="inbox-review">
          {L.viewDetails}
        </Button>
      </div>
    </li>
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

/** Suggest a learning: a short title, the text, optionally the note it goes in.
 *  Opened from the header, or from a Dreaming topic with its name filled in. */
function SuggestForm({ base, initialTitle = "", onClose, onDone }: { base: string; initialTitle?: string; onClose: () => void; onDone: () => void }) {
  const [more, setMore] = useState(false);
  const [f, setF] = useState({ title: initialTitle, text: "", file: "", replace: "", why: "" });
  const [busy, setBusy] = useState(false);
  const send = async () => {
    setBusy(true);
    try {
      await post(hubUrl(base, "/api/learnings"), {
        title: f.title, text: f.text, file: f.file || undefined, topic: f.file ? undefined : f.title, replace: f.replace || undefined, why: f.why || undefined,
      });
      toast(L.suggested);
      onDone();
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="hz-learn-panel flex flex-col gap-2" data-testid="learning-suggest">
      <h3 className="m-0 text-[14px] font-medium text-ink">{L.suggest}</h3>
      <label className="hz-label" htmlFor="suggest-title">{L.suggestTitle}</label>
      <input id="suggest-title" className="hz-input text-[13.5px]" placeholder={L.suggestTitle} maxLength={80} value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} aria-label={L.suggestTitle} data-testid="suggest-title" />
      <span className="text-[12px] text-mute">{L.suggestTitleHint(f.title.length)}</span>
      <label className="hz-label mt-1" htmlFor="suggest-text">{L.suggestText}</label>
      <textarea id="suggest-text" className="hz-input min-h-[96px] text-[13.5px]" maxLength={2000} placeholder={L.suggestText} value={f.text} onChange={(e) => setF({ ...f, text: e.target.value })} aria-label={L.suggestText} data-testid="suggest-text" />
      <label className="hz-label mt-1" htmlFor="suggest-why">{L.suggestWhyLabel}</label>
      <input id="suggest-why" className="hz-input text-[13px]" placeholder={L.suggestWhy} value={f.why} onChange={(e) => setF({ ...f, why: e.target.value })} aria-label={L.suggestWhy} data-testid="suggest-why" />
      {more ? (
        <>
          <label className="hz-label mt-1" htmlFor="suggest-file">{L.suggestFileLabel}</label>
          <input id="suggest-file" className="hz-input font-mono text-[12.5px]" placeholder={L.suggestFile} value={f.file} onChange={(e) => setF({ ...f, file: e.target.value })} aria-label={L.suggestFile} data-testid="suggest-file" />
          <span className="text-[12px] text-mute">{L.suggestFileHint}</span>
          {f.file && (<>
            <label className="hz-label mt-1" htmlFor="suggest-replace">{L.suggestReplaceLabel}</label>
            <textarea id="suggest-replace" className="hz-input min-h-[48px] text-[13px]" placeholder={L.suggestReplace} value={f.replace} onChange={(e) => setF({ ...f, replace: e.target.value })} aria-label={L.suggestReplace} data-testid="suggest-replace" />
            <span className="text-[12px] text-mute">{L.suggestReplaceHint}</span>
          </>)}
        </>
      ) : (
        <button type="button" className="hz-link-btn self-start" onClick={() => setMore(true)} data-testid="suggest-more">
          {L.suggestMore}
        </button>
      )}
      <div className="mt-1 flex justify-end gap-2">
        <Button size="sm" onClick={onClose}>
          {t.memory.cancel}
        </Button>
        <Button size="sm" variant="primary" loading={busy} disabled={!f.title.trim() || !f.text.trim()} onClick={send} data-testid="suggest-send">
          {L.editSend}
        </Button>
      </div>
    </div>
  );
}

type DetailProps = {
  base: string;
  id: number;
  items: Learning[];
  canSuggest: boolean;
  agentName: string;
  /** Where the back link goes, by name: the tab this was opened from. */
  back: string;
  onOpen: (id: number) => void;
  onBack: () => void;
  onChanged: () => void;
};

/** One learning. In use: Edit and Stop using, unless a change already waits on
 *  it, which the page says instead. Waiting: what it changes, Try it, Approve
 *  or Reject. An edit or a stop names the learning it changes. */
function LearningDetail({ base, id, items, canSuggest, agentName, back, onOpen, onBack, onChanged }: DetailProps) {
  const { item, setItem, error, load, url } = useLearning(base, id);
  const undo = useLearningUndo(item, url, setItem);
  const [mode, setMode] = useState<"edit" | "stop" | null>(null);
  const [trying, setTrying] = useState(false);
  const pending = item?.status === "pending";
  const worse = item?.eval_check?.summary?.worse ?? 0;
  // A change already waiting on this learning, from the list the page has.
  const waitingAll = waitingOn(items, id);
  const waiting = waitingAll[0];
  const earlier = decidedOn(items, id);
  const nameOf = useNames(undefined, [...waitingAll, ...earlier].flatMap((w) => [w.proposed_by, w.decided_by]));
  const withdraw = item?.mine && (
    <Button size="sm" variant="ghost" loading={undo.busy} onClick={undo.run} data-testid="learning-undo">
      {L.withdraw}
    </Button>
  );
  const after = (next: Learning | null) => {
    setMode(null);
    if (next) setItem(next);
    void load();
    onChanged();
  };
  return (
    <div className="flex flex-col gap-3" data-testid="learning-detail">
      {!item && <div className="hz-detail-head"><BackButton label={back} onClick={onBack} testId="learning-back" /></div>}
      {error && <Notice tone="error">{error}</Notice>}
      {item && (
        <>
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
            <div className="hz-detail-head">
              <BackButton label={back} onClick={onBack} testId="learning-back" />
              <h3 className="m-0 flex min-w-0 flex-wrap items-center gap-2.5 text-[16px] font-medium text-ink">
                {pending && !item.change ? <KindBadge kind="new" /> : <ChangeTag c={item} />}
                <span>{labelOf(item)}</span>
              </h3>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <StatusDot status={shownStatus(item)} />
              {/* Edit and Stop using act on a learning, never on a change row (it names its learning below). */}
              {item.status === "approved" && !item.undoes && canSuggest && !waiting && !mode && (
                <>
                  <Button size="sm" icon={<Pencil size={14} aria-hidden />} onClick={() => setMode("edit")} data-testid="learning-edit">
                    {L.edit}
                  </Button>
                  <Button size="sm" className="!text-danger" icon={<CircleStop size={14} aria-hidden />} onClick={() => setMode("stop")} data-testid="learning-retire">
                    {L.retire}
                  </Button>
                </>
              )}
            </div>
          </div>
          <div className="hz-byline">
            <ByLine c={item} />
            {item.conversation_id && (
              <a href={`/c/${item.conversation_id}`}>{t.memory.fromChat}</a>
            )}
            {item.undoes && (
              <button type="button" className="underline underline-offset-2 hover:text-ink" onClick={() => onOpen(item.undoes!)} data-testid="learning-target">
                {L.openTarget}
              </button>
            )}
            {item.status !== "pending" && item.decided_by && (
              <p className="hz-byline m-0" title={whenFull(item.decided_at)} data-testid="learning-status">
                {L.verbBy(L.decidedVerb[item.status] ?? "")} <By actor={item.decided_by} /> <span>{when(item.decided_at)}</span>
              </p>
            )}
          </div>
          {/* The edits and stops of this learning: the ones still waiting, then what became of earlier
              ones, so a refused or withdrawn one isn't simply gone. */}
          {waitingAll.length + earlier.length > 0 && (
            <ul className="m-0 flex list-none flex-col gap-1 p-0 text-[13px] text-secondary" data-testid="learning-earlier">
              {[...waitingAll, ...earlier].map((w) => (
                <li key={w.id}>
                  <button type="button" className="hz-inline-link" onClick={() => onOpen(w.id)}>
                    {L.changeRequest[w.change ?? "edit"]}
                  </button>
                  {" · "}
                  {w.status === "pending" ? `${learningStatus(w, nameOf)} · ${L.askedBy(w.source === "dreaming" ? L.source.dreaming : nameOf(w.proposed_by), when(w.created_at))}` : learningStatus(w, nameOf)}
                </li>
              ))}
            </ul>
          )}
          {mode === "stop" && <StopUsing url={url} item={item} agentName={agentName} onCancel={() => setMode(null)} onDone={after} />}
          {mode === "edit" && <EditLearning url={url} item={item} onCancel={() => setMode(null)} onDone={after} />}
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
          {!mode && <ChangeView base={base} item={item} />}
          {worse > 0 && (
            <p className="m-0 text-[13px] text-danger" data-testid="learning-eval-worse">
              {L.checkWorse(worse)}
            </p>
          )}
          {pending && trying && <TryIt url={url} onClose={() => setTrying(false)} />}
          {pending && item.can_review && (
            <LearningDecide
              item={item}
              url={url}
              onDone={(c) => (setItem(c), onChanged())}
              onStale={() => void load()}
              more={
                <>
                  <Button size="sm" aria-expanded={trying} onClick={() => setTrying(!trying)} data-testid="learning-try">
                    <FlaskConical size={14} aria-hidden /> {L.tryIt}
                  </Button>
                  {withdraw}
                </>
              }
            />
          )}
          {pending && !item.can_review && (
            <div className="hz-decide-bar">
              <span className="text-[12.5px] text-mute">{L.level[item.level] ?? L.level.knowledge}</span>
              <span className="flex-1" />
              {withdraw}
            </div>
          )}
          {undo.failure && <p className="m-0 text-[12.5px] text-danger">{undo.failure}</p>}
        </>
      )}
    </div>
  );
}

/** Stop using, with a confirm step that says what happens. A reviewer's stop
 *  applies now; anyone else's waits for review, on the same learning. */
function StopUsing({ url, item, agentName, onCancel, onDone }: { url: string; item: Learning; agentName: string; onCancel: () => void; onDone: (c: Learning | null) => void }) {
  const [why, setWhy] = useState("");
  const [busy, setBusy] = useState(false);
  const now = !!item.can_review;
  const stop = async () => {
    setBusy(true);
    try {
      const out = await post<Learning>(`${url}/change`, { action: "retire", why: why.trim() || undefined, now, revision: item.revision, digest: item.digest });
      toast(out.status === "approved" ? L.stopped : L.stopSent);
      onDone(null);
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
      // It changed meanwhile: close this and show it as it stands now.
      if (e instanceof ApiError && e.status === 409) onDone(null);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="hz-learn-panel flex flex-col gap-2" role="dialog" aria-label={L.stopTitle} data-testid="learning-stop">
      <h4 className="m-0 text-[14px] font-medium text-ink">{L.stopTitle}</h4>
      <p className="m-0 text-[13px] text-secondary">{now ? L.stopNow(agentName) : L.stopAsk}</p>
      {item.changes && <ChangeDiff changes={undoOf(item.changes)} limit={12} />}
      <input className="hz-input !max-w-none text-[13px]" placeholder={L.stopReason} value={why} onChange={(e) => setWhy(e.target.value)} aria-label={L.stopReason} data-testid="learning-stop-why" />
      <div className="flex justify-end gap-2">
        <Button size="sm" variant="ghost" onClick={onCancel}>
          {t.memory.cancel}
        </Button>
        <Button size="sm" variant="danger" loading={busy} onClick={stop} data-testid="learning-stop-confirm">
          {L.retire}
        </Button>
      </div>
    </div>
  );
}

/** Edit: the text, filled in. It goes to review; the learning stays in use meanwhile. */
function EditLearning({ url, item, onCancel, onDone }: { url: string; item: Learning; onCancel: () => void; onDone: (c: Learning | null) => void }) {
  const [text, setText] = useState(item.new_text ?? "");
  const [why, setWhy] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async () => {
    setBusy(true);
    try {
      await post<Learning>(`${url}/change`, { action: "edit", text, why: why.trim() || undefined });
      toast(L.editSent);
      onDone(null);
    } catch (e) {
      toast(errText(e, L.unknownOutcome), "error");
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="hz-learn-panel flex flex-col gap-2" data-testid="learning-edit-panel">
      <h4 className="m-0 text-[14px] font-medium text-ink">{L.editTitle}</h4>
      <FilePath path={item.path} />
      <textarea className="hz-input !max-w-none min-h-[140px] text-[13.5px]" maxLength={2000} value={text} onChange={(e) => setText(e.target.value)} aria-label={L.suggestText} data-testid="learning-edit-text" />
      <input className="hz-input !max-w-none text-[13px]" placeholder={L.editWhy} value={why} onChange={(e) => setWhy(e.target.value)} aria-label={L.editWhy} data-testid="learning-edit-why" />
      <p className="m-0 text-[12.5px] text-mute">{L.editNote}</p>
      <div className="flex justify-end gap-2">
        <Button size="sm" variant="ghost" onClick={onCancel}>
          {t.memory.cancel}
        </Button>
        <Button size="sm" variant="primary" loading={busy} disabled={!text.trim() || text.trim() === (item.new_text ?? "").trim()} onClick={send} data-testid="learning-edit-send">
          {L.editSend}
        </Button>
      </div>
    </div>
  );
}

/** Ask one question with the change applied. Nothing is saved. */
function TryIt({ url, onClose }: { url: string; onClose: () => void }) {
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
    <section className="hz-learn-panel flex flex-col gap-2.5" aria-label={L.tryTitle} data-testid="learning-try-panel">
      <div className="flex items-center justify-between gap-3">
        <h4 className="m-0 text-[14px] font-medium text-ink">
          {L.tryTitle} <span className="text-[12.5px] font-normal text-mute">{L.tryNote}</span>
        </h4>
        <Button size="sm" variant="ghost" onClick={onClose} aria-label={t.close} data-testid="learning-try-close">
          <X size={15} aria-hidden />
        </Button>
      </div>
      <div className="flex gap-2">
        <input className="hz-input !max-w-none flex-1 text-[13.5px]" autoFocus value={q} placeholder={L.tryQuestion} onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && q.trim() && !busy && void ask()} aria-label={L.tryQuestion} data-testid="learning-try-q" />
        <Button size="sm" loading={busy} disabled={!q.trim()} onClick={ask} data-testid="learning-try-ask">
          {L.tryAsk}
        </Button>
      </div>
      {out && (
        <div className="flex flex-col gap-1" data-testid="learning-try-answer">
          <p className="m-0 text-[12px] text-mute">{L.tryAnswer}</p>
          <MarkdownBlock text={out.answer} className="rounded-[8px] bg-[var(--hz-hover)] p-3 text-[13.5px] text-ink" />
        </div>
      )}
    </section>
  );
}

/** Each action's badge, in the colours of To review: green for in use, amber for an edit or a wait, red for refused or stopped. */
const HISTORY_LOOK: Record<string, [keyof typeof HISTORY_ICONS, string]> = {
  suggested: ["plus", "is-agent"], suggest: ["plus", "is-agent"], offer_made: ["plus", "is-agent"], offer_accepted: ["check", "is-agent"],
  approved: ["check", "is-new"], published: ["check", "is-new"], publish_pushed: ["check", "is-new"], publish_committed: ["check", "is-new"],
  edited: ["pencil", "is-edit"], publish_waiting: ["pencil", "is-edit"], publish_branch: ["pencil", "is-edit"],
  rejected: ["x", "is-retire"], retired: ["stop", "is-retire"], reversed: ["stop", "is-retire"], publish_failed: ["x", "is-retire"], publish_blocked: ["x", "is-retire"],
  withdrawn: ["stop", "is-agent"], expired: ["stop", "is-agent"], setting_changed: ["settings", "is-agent"],
  dreaming_run: ["dream", "is-weekly"], dreaming_cancelled: ["dream", "is-agent"],
};
const HISTORY_ICONS = { plus: Plus, check: Check, pencil: Pencil, x: X, stop: CircleStop, settings: Settings2, dream: Sparkles } as const;

/** The action in words. An offer says what was offered. */
function historyAction(r: HistoryRow): string {
  if (r.action === "offer_made") return r.detail?.target === "me" ? L.offeredMe : L.offeredTeam;
  return L.actions[r.action] ?? L.actions.other;
}

/** The day a row belongs under, and its time. */
const dayOf = (r: HistoryRow) => when(r.at).replace(/^./, (x) => x.toUpperCase());
const timeOf = (r: HistoryRow) => whenAt(r.at).split(" ").pop();

/** Who did what to which learning, by day. View opens the change itself. */
function HistoryList({ base, items, onOpen, onOpenRun }: { base: string; items: Learning[]; onOpen: (id: number) => void; onOpenRun: (run: number) => void }) {
  const [rows, setRows] = useState<HistoryRow[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [canExport, setCanExport] = useState(false);
  useEffect(() => {
    get<{ items: HistoryRow[]; can_export?: boolean }>(hubUrl(base, "/api/learnings/history")).then((r) => (setRows(r.items), setCanExport(r.can_export ?? true)), (e) => setError(errText(e, L.loadFailed)));
  }, [base]);
  const exportCsv = canExport && (
    <Button size="sm" icon={<Download size={14} aria-hidden />} onClick={() => window.open(hubUrl(base, "/api/learnings/history/export"), "_blank")} data-testid="history-export">
      {L.historyExport}
    </Button>
  );
  return (
    <div className="flex flex-col gap-3" data-testid="learning-history">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="m-0 text-[13px] text-secondary">{L.historyLede}</p>
        {exportCsv}
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      {!rows && !error && <p className="text-mute">{L.loading}</p>}
      {rows && rows.length === 0 && <p className="m-0 text-mute">{L.historyEmpty}</p>}
      {rows && rows.length > 0 && (
        <div className="hz-dream-runs" role="table" aria-label={L.tabs.history}>
          <div className="hz-hist-row is-head" role="row">
            <span role="columnheader">{t.dreaming.cols.when}</span>
            <span role="columnheader">{L.historyCols.who}</span>
            <span role="columnheader">{t.dreaming.cols.what}</span>
            <span role="columnheader">{L.cols.learning}</span>
            <span />
          </div>
          {rows.map((r, i) => {
            const c = r.kind === "learning" && r.target ? items.find((x) => String(x.id) === r.target) : undefined;
            const [icon, look] = r.refused ? (["x", "is-retire"] as const) : HISTORY_LOOK[r.action] ?? (["plus", "is-agent"] as const);
            const Icon = HISTORY_ICONS[icon];
            const label = r.title && r.kind === "learning" ? r.title : c ? labelOf(c) : "";
            const change = r.change ?? c?.change;
            const found = r.action === "dreaming_run" && typeof r.detail?.proposed === "number" ? r.detail.proposed : null;
            const run = r.kind === "dreaming" && r.action === "dreaming_run" && r.target ? Number(r.target) : null;
            const open = c ? () => onOpen(c.id) : run ? () => onOpenRun(run) : undefined;
            // "Suggested" on an edit or a stop reads "Edit: suggested", so the row says what was decided.
            const what = `${historyAction(r)}${r.refused ? ` (${L.refused})` : ""}`;
            return (
              <Fragment key={r.id}>
                {(i === 0 || dayOf(rows[i - 1]) !== dayOf(r)) && <div className="hz-hist-day" role="row"><span role="cell">{dayOf(r)}</span></div>}
                <div className={cx("hz-hist-row", open && "is-link")} role="row" data-testid="history-row"
                  onClick={(e) => open && !(e.target as Element).closest("a, button") && open()}>
                  <span role="cell" className="tabular-nums text-secondary" title={whenFull(r.at)}>{timeOf(r)}</span>
                  <span role="cell" className="min-w-0"><By actor={r.actor} run={c?.dream_run ?? run} /></span>
                  <span role="cell">
                    <span className={cx("hz-kind is-wrap", look)}>
                      <Icon size={13} strokeWidth={2.25} aria-hidden />
                      <span className="hz-cap">{change ? L.historyChange[change](what) : what}</span>
                    </span>
                  </span>
                  <span role="cell" className="min-w-0">
                    {label && (
                      <>
                        <span className="block truncate font-semibold text-ink" title={label}>{label}</span>
                        {!(r.lines && r.lines.length > 0) && <FilePath path={r.path ?? c?.path ?? ""} />}
                      </>
                    )}
                    {r.lines && r.lines.length > 0 && <span className="hz-review-what">{whatChanges(r.lines, r.path ?? c?.path)}</span>}
                    {r.kind === "setting" && r.title && <span className="text-ink">{L.settingTurned(r.title, r.detail?.after)}</span>}
                    {found !== null && <span className="text-ink">{r.detail?.dry_run ? t.dreaming.headline.preview : found ? t.dreaming.headline.proposed(found) : t.dreaming.headline.none}</span>}
                    {r.kind === "hub_change" && r.title && <span className="text-ink" data-testid="history-change">{L.agentChange(r.title)}</span>}
                  </span>
                  <span role="cell" className="flex justify-end">
                    {open && <Button size="sm" onClick={open} aria-label={`${L.view}: ${label || historyAction(r)}`} data-testid="history-view">{L.view}</Button>}
                  </span>
                </div>
              </Fragment>
            );
          })}
        </div>
      )}
    </div>
  );
}
