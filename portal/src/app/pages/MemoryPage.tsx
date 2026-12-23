// Settings > Memory: the short notes an agent keeps about you
// (hubzoid.memories), each with where it came from. Read, add, edit, delete,
// download or delete everything. Below, folded: Privacy, with the two
// choices, your own feedback and who opened your chats.
import { Select } from "../components/Select";
import { displayName } from "../lib/format";
import { useNames } from "../lib/people";
import { useCallback, useEffect, useState } from "react";
import { ApiError, del, get, hubUrl, patch, post, put } from "../lib/api";
import { useApp } from "../lib/app-context";
import { t } from "../i18n/en";
import { Button, ConfirmDialog, Notice } from "../components/ui";
import { Fold } from "../components/Fold";
import { toast } from "../components/toast";
import { when, whenAt, whenFull, type MemoryEntry, type Signal } from "../lib/learning";

const M = t.memory;
const R = t.review;
const MAX = 500;
type Page = { items: MemoryEntry[]; on: boolean; budget: number; used: number; tidy_suggested: boolean };
type Tidy = { remove: { id: number; text: string; kept_in: number }[]; applied?: boolean };
type Read = { at: number; reviewer: string; action: string; via: string; chats: number };

const errText = (e: unknown, fallback: string) => (e instanceof ApiError && e.hasServerMessage ? e.message : fallback);

/** The agents are still being read, so which one a link names isn't known yet. */
export function useAgentsLoading(): boolean {
  const { status, list } = useApp().agents;
  return status === "loading" && list.length === 0;
}

/** The ?name= values after the hash path of a settings page. */
export const hashQuery = () => new URLSearchParams(location.hash.split("?")[1] ?? "");

/** The agent picker shared by the Memory, Learnings and Conversations pages.
 *  ``initial`` is the agent a link names; ``unknown`` says that this person has
 *  no such agent, so what the link points at isn't opened on another one.
 *  ``ref`` names the chosen agent in a link, when there is more than one. */
export function useAgentChoice(fixedHub?: string, initial?: string | null, onPick?: (id: string) => void) {
  const app = useApp();
  const agents = app.agents.list;
  const fixed = fixedHub ? agents.find((a) => a.hub === fixedHub || a.id === fixedHub) : undefined;
  // A link from a chat names its agent (id, hub or API address): start there, still free to switch.
  const start = initial ? agents.find((a) => a.id === initial || a.hub === initial || a.api_base === initial) : undefined;
  const [picked, setPicked] = useState<string | null>(null);
  const agent = fixed ?? agents.find((a) => a.id === picked) ?? start ?? agents[0];
  const pick = onPick ?? setPicked;   // a page that keeps the agent in its link hands it back as ``initial``
  const picker =
    agents.length > 1 && !fixed ? (
      <label className="flex items-center gap-2 text-[13px] text-secondary">
        {M.agent}
        <Select className="!w-auto" aria-label={M.agent} value={agent?.id ?? ""} onValueChange={pick}
          options={agents.map((a) => ({ value: a.id, label: displayName(a.name) }))} />
      </label>
    ) : agents.length === 1 && !fixed && agent ? (
      // One agent: still say which one the page is about.
      <p className="m-0 flex items-center gap-2 text-[13px] text-secondary" data-testid="agent-only">
        {M.agent} <strong className="font-medium text-ink">{displayName(agent.name)}</strong>
      </p>
    ) : null;
  return { agent, base: agent?.api_base ?? "", picker, unknown: !!initial && !start && agents.length > 0, ref: agents.length > 1 ? agent?.id : undefined };
}

export default function MemoryPage() {
  const { base, picker } = useAgentChoice();
  const url = (p: string) => hubUrl(base, p);
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [editing, setEditing] = useState<{ id: number; text: string; revision: number } | null>(null);
  const [confirmAll, setConfirmAll] = useState(false);
  const [tidy, setTidy] = useState<Tidy | null>(null);

  const load = useCallback(async () => {
    setError(null);
    setPage(null); // another agent's entries never stay on screen
    try {
      setPage(await get<Page>(hubUrl(base, "/api/memories")));
    } catch (e) {
      setError(errText(e, M.loadFailed));
    }
  }, [base]);
  useEffect(() => {
    void load();
  }, [load]);

  const act = async (key: string, fn: () => Promise<unknown>, done?: string) => {
    setBusy(key);
    try {
      await fn();
      if (done) toast(done);
      await load();
      return true;
    } catch (e) {
      if (e instanceof ApiError && e.code === "revision_conflict") {
        toast(M.conflict, "error");
        await load();
      } else toast(errText(e, M.saveFailed), "error");
      return false;
    } finally {
      setBusy(null);
    }
  };

  const add = () => act("add", () => post(url("/api/memories"), { text: draft }), M.added).then((ok) => ok && setDraft(""));
  const saveEdit = () =>
    editing &&
    act("edit", () => patch(url(`/api/memories/${editing.id}`), { text: editing.text, expected_revision: editing.revision }), M.saved).then(
      (ok) => ok && setEditing(null),
    );
  const remove = (id: number) => act(`del-${id}`, () => del(url(`/api/memories/${id}`)), M.removed);
  const clearAll = async () => {
    setBusy("all");
    try {
      const out = await del<{ deleted: number }>(url("/api/memories"));
      toast(M.cleared(out.deleted));
      setConfirmAll(false);
      await load();
    } catch (e) {
      toast(errText(e, M.saveFailed), "error");
    } finally {
      setBusy(null);
    }
  };
  const previewTidy = async () => {
    setBusy("tidy");
    try {
      setTidy(await post<Tidy>(url("/api/memories/tidy"), { apply: false }));
    } catch (e) {
      toast(errText(e, M.saveFailed), "error");
    } finally {
      setBusy(null);
    }
  };
  const applyTidy = () => act("tidy-apply", () => post(url("/api/memories/tidy"), { apply: true }), M.tidied).then(() => setTidy(null));

  return (
    <div className="flex flex-col gap-4" data-testid="memory">
      {picker}
      {error && <Notice tone="error">{error}</Notice>}
      {!page && !error && <p className="text-mute">{M.loading}</p>}
      {page && !page.on && <p className="m-0 text-[13px] text-mute">{M.off}</p>}
      {page && (
        <>
          <div className="flex gap-2">
            <input className="hz-input flex-1 text-[13.5px]" value={draft} maxLength={MAX} placeholder={M.addPlaceholder}
              onChange={(e) => setDraft(e.target.value)} onKeyDown={(e) => e.key === "Enter" && draft.trim() && void add()}
              aria-label={M.addPlaceholder} disabled={!page.on} data-testid="memory-new" />
            <Button variant="primary" size="sm" loading={busy === "add"} disabled={!draft.trim() || !!busy || !page.on} onClick={add} data-testid="memory-add">
              {M.add}
            </Button>
          </div>
          {page.items.length === 0 ? (
            // With Memory off the line above says it all: one line, not two.
            page.on && <p className="m-0 text-[13px] text-mute">{M.empty}</p>
          ) : (
            <ul className="m-0 flex list-none flex-col p-0" data-testid="memory-list">
              {page.items.map((m) => (
                <li key={m.id} className="flex items-start gap-3 border-b border-line py-2.5 last:border-0" data-testid="memory-entry">
                  {editing?.id === m.id ? (
                    <div className="flex flex-1 flex-col gap-2">
                      <textarea className="hz-input min-h-[64px] text-[13.5px]" value={editing.text} maxLength={MAX}
                        onChange={(e) => setEditing({ ...editing, text: e.target.value })} aria-label={M.edit} data-testid="memory-edit-text" />
                      <div className="flex gap-2">
                        <Button size="sm" variant="primary" loading={busy === "edit"} disabled={!editing.text.trim() || editing.text === m.text} onClick={saveEdit} data-testid="memory-edit-save">
                          {M.save}
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => setEditing(null)}>
                          {M.cancel}
                        </Button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="min-w-0 flex-1">
                        <p className="m-0 whitespace-pre-wrap text-[13.5px] text-ink">{m.text}</p>
                        <p className="m-0 text-[12px] text-mute" title={whenFull(m.updated_at)}>
                          {M.origin[m.origin] ?? M.origin.unknown} · {when(m.updated_at)}
                          {m.conversation_id && (
                            <>
                              {" · "}
                              <a href={`/c/${m.conversation_id}`}>{M.fromChat}</a>
                            </>
                          )}
                        </p>
                      </div>
                      <Button size="sm" variant="ghost" onClick={() => setEditing({ id: m.id, text: m.text, revision: m.revision })} data-testid="memory-edit">
                        {M.edit}
                      </Button>
                      <Button size="sm" variant="ghost" loading={busy === `del-${m.id}`} onClick={() => remove(m.id)} data-testid="memory-delete">
                        {M.remove}
                      </Button>
                    </>
                  )}
                </li>
              ))}
            </ul>
          )}
          {page.budget > 0 && page.used / page.budget >= 0.8 && (
            <p className="m-0 text-[12px] text-secondary" data-testid="memory-used">
              {M.used(page.used, page.budget)}
            </p>
          )}
          {tidy && (
            <div className="flex flex-col gap-2" data-testid="memory-tidy-preview">
              <p className="m-0 text-[13px] text-secondary">{tidy.remove.length ? M.tidyPreview : M.tidyNothing}</p>
              <ul className="m-0 pl-5 text-[13px] text-mute">
                {tidy.remove.map((r) => (
                  <li key={r.id}>{r.text}</li>
                ))}
              </ul>
              <div className="flex gap-2">
                <Button size="sm" variant="primary" disabled={!tidy.remove.length} loading={busy === "tidy-apply"} onClick={applyTidy}>
                  {M.tidyApply}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setTidy(null)}>
                  {M.cancel}
                </Button>
              </div>
            </div>
          )}
          <div className="hz-quiet-row">
            {page.tidy_suggested && !tidy && (
              <button type="button" className="hz-link-btn" disabled={busy === "tidy"} onClick={previewTidy} title={M.tidyHint} data-testid="memory-tidy">
                {M.tidy}
              </button>
            )}
            {page.items.length > 0 && (
              <button type="button" className="hz-link-btn" onClick={() => window.open(url("/api/memories/export"), "_blank")} data-testid="memory-download">
                {M.download}
              </button>
            )}
            {page.items.length > 0 && (
              <button type="button" className="hz-link-btn" onClick={() => setConfirmAll(true)} data-testid="memory-clear">
                {M.clear}
              </button>
            )}
          </div>
          <ConfirmDialog open={confirmAll} onOpenChange={setConfirmAll} title={M.clearTitle} body={M.clearBody} confirmLabel={M.clear} busy={busy === "all"} onConfirm={clearAll} />
          <Fold title={M.privacy} testid="memory-privacy" defaultOpen={/[?&]privacy=1/.test(location.hash)}>
            <MySignals base={base} />
            <MyReads base={base} />
          </Fold>
        </>
      )}
    </div>
  );
}

/** Your corrections and ratings, with Remove, and the two opt-outs. */
function MySignals({ base }: { base: string }) {
  const [rows, setRows] = useState<Signal[] | null>(null);
  const [opt, setOpt] = useState<{ signals: boolean; offers: boolean } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    try {
      const [s, o] = await Promise.all([
        get<{ signals: Signal[] }>(hubUrl(base, "/api/signals?mine=true")),
        get<{ signals: boolean; offers: boolean }>(hubUrl(base, "/api/signals/opt-out")),
      ]);
      setRows(s.signals.filter((x) => x.status === "active" && x.kind !== "undo" && x.kind !== "regenerate"));
      setOpt(o);
      setError(null);
    } catch (e) {
      setError(errText(e, M.loadFailed));
    }
  }, [base]);
  useEffect(() => {
    void load();
  }, [load]);
  const remove = async (id: number) => {
    try {
      await del(hubUrl(base, `/api/signals/${id}`));
      toast(M.signalRemoved);
      await load();
    } catch (e) {
      toast(errText(e, M.saveFailed), "error");
    }
  };
  const flip = async (key: "signals" | "offers") => {
    if (!opt) return;
    try {
      setOpt(await put<{ signals: boolean; offers: boolean }>(hubUrl(base, "/api/signals/opt-out"), { [key]: !opt[key] }));
    } catch (e) {
      toast(errText(e, M.saveFailed), "error");
    }
  };
  return (
    <div className="flex flex-col gap-4">
      {opt && (
        <div className="flex flex-col gap-1.5" data-testid="my-choices">
          {(["signals", "offers"] as const).map((k) => (
            <label key={k} className="flex cursor-pointer items-center gap-2 text-[13px] text-secondary">
              {/* The server stores opt-outs. The box shows the positive choice. */}
              <input type="checkbox" checked={!opt[k]} onChange={() => flip(k)} data-testid={`optout-${k}`} />
              {k === "signals" ? M.allowImprove : M.allowOffers}
            </label>
          ))}
        </div>
      )}
      <section className="flex flex-col gap-1.5" data-testid="my-signals">
        <h3 className="m-0 text-[13.5px] font-medium text-ink">
          {M.signalsTitle}
          {rows && rows.length > 0 ? ` (${rows.length})` : ""}
        </h3>
        <p className="m-0 text-[12.5px] text-mute">{M.signalsLede}</p>
        {error && <p className="m-0 text-[13px] text-danger">{error}</p>}
        {rows && rows.length === 0 && <p className="m-0 text-[13px] text-mute">{M.signalsEmpty}</p>}
        {rows && rows.length > 0 && (
          <ul className="m-0 flex list-none flex-col p-0">
            {rows.map((s) => (
              <li key={s.id} className="flex items-center gap-3 border-b border-line py-2 last:border-0" data-testid="my-signal">
                <span className="text-[13px] text-ink">{M.kinds[s.kind] ?? s.kind}</span>
                <span className="min-w-0 flex-1 truncate text-[12.5px] text-mute">{[s.note, when(s.created_at)].filter(Boolean).join(" · ")}</span>
                <button type="button" className="hz-correction-remove" onClick={() => remove(s.id)} data-testid="my-signal-remove">
                  {t.signals.remove}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

/** Who opened my chats. A failed load says so, never "Nobody". */
function MyReads({ base }: { base: string }) {
  const [rows, setRows] = useState<Read[] | null>(null);
  const [failed, setFailed] = useState(false);
  const nameOf = useNames(base, rows?.map((r) => r.reviewer) ?? []);
  useEffect(() => {
    setRows(null);
    setFailed(false);
    get<{ items: Read[] }>(hubUrl(base, "/api/review/my-reads")).then((r) => setRows(r.items ?? []), () => setFailed(true));
  }, [base]);
  return (
    <section className="flex flex-col gap-1.5" data-testid="my-reads">
      <h3 className="m-0 text-[13.5px] font-medium text-ink">{R.myReads}</h3>
      {failed && <p className="m-0 text-[13px] text-danger">{R.myReadsFailed}</p>}
      {rows && rows.length === 0 && <p className="m-0 text-[13px] text-mute">{R.myReadsEmpty}</p>}
      {rows && rows.length > 0 && (
        <ul className="m-0 flex list-none flex-col p-0 text-[13px]">
          {rows.map((r, i) => (
            <li key={i} className="border-b border-line py-1.5 text-secondary last:border-0" data-testid="my-read" title={whenFull(r.at)}>
              {whenAt(r.at)} · {nameOf(r.reviewer)} {R.action[r.action] ?? r.action} {R.chats(r.chats)}
            </li>
          ))}
        </ul>
      )}
      {rows && <p className="m-0 text-[12.5px] text-mute" data-testid="my-reads-admins">{R.myReadsAdmins}</p>}
    </section>
  );
}
