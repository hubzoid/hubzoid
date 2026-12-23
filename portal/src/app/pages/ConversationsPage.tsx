// Settings > Conversations: people with "Review conversations" on an agent
// read its chats, read only, to improve it. Every list, search and read is
// logged before it shows. The owner sees and exports the log. Without the
// permission this page explains it and makes no attempt (a refused attempt
// is logged too).
import { useCallback, useEffect, useState } from "react";
import { ApiError, enc, get, hubUrl } from "../lib/api";
import { t } from "../i18n/en";
import { Button, Notice, cx } from "../components/ui";
import { hashQuery, useAgentChoice, useAgentsLoading } from "./MemoryPage";
import { shortName, when, whenAt, whenFull, type ReviewChat, type ReviewLogRow } from "../lib/learning";
import { MarkdownBlock } from "../chat/Markdown";
import { humanTool, toolLabel } from "../chat/parts";

const R = t.review;
const FILTERS = ["all", "correction", "rating_down", "failed", "finding"] as const;
type Notice_ = { active: boolean; text: string | null; can_review: boolean; owner: boolean };
type Chat = { id: string; title: string; owner: string; messages: { id: string; role: string; text: string; at: number; failed: boolean; tools: { name: string; failed: boolean }[] }[]; note: string };

const errText = (e: unknown, fallback: string) => (e instanceof ApiError && e.hasServerMessage ? e.message : fallback);

/** ?agent= and ?id= open one chat straight away (a link from a Dreaming topic),
 *  through the same audited view. A chat is on one agent, so a link waits for the agents. */
export default function ConversationsPage() {
  return useAgentsLoading() ? <p className="text-mute">{t.loading}</p> : <Conversations />;
}

function Conversations() {
  const [link, setLink] = useState(() => ({ agent: hashQuery().get("agent"), id: hashQuery().get("id") }));
  // Once another agent is picked, or the chat is closed, the link has done its work.
  const leave = (agent: string | null) => {
    setLink({ agent, id: null });
    history.replaceState(null, "", `/settings#/me/conversations${agent ? `?agent=${enc(agent)}` : ""}`);
  };
  const { base, picker, unknown, ref } = useAgentChoice(undefined, link.agent, leave);
  const [me, setMe] = useState<Notice_ | null>(null);
  const [view, setView] = useState<"chats" | "log">("chats");
  useEffect(() => {
    setMe(null);
    get<Notice_>(hubUrl(base, "/api/review/notice")).then(setMe, () => setMe({ active: false, text: null, can_review: false, owner: false }));
  }, [base]);
  return (
    <div className="flex flex-col gap-4" data-testid="conversations">
      {picker}
      {!me && <p className="text-mute">{t.loading}</p>}
      {me && !me.can_review && !me.owner && <Notice tone="info">{R.noRight}</Notice>}
      {me && (me.can_review || me.owner) && (
        <>
          {me.owner && (
            <div className="flex gap-1.5" role="group">
              <button type="button" className="hz-chip" aria-pressed={view === "chats"} onClick={() => setView("chats")}>
                {R.title}
              </button>
              <button type="button" className="hz-chip" aria-pressed={view === "log"} onClick={() => setView("log")} data-testid="review-log-tab">
                {R.logTitle}
              </button>
            </div>
          )}
          {view === "log" ? <ReadLog base={base} /> : me.can_review ? <Chats key={base} base={base} first={unknown ? null : link.id} onLeave={() => link.id && leave(ref ?? null)} /> : <Notice tone="info">{R.noRight}</Notice>}
        </>
      )}
    </div>
  );
}

function Chats({ base, first, onLeave }: { base: string; first: string | null; onLeave: () => void }) {
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>("all");
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState<{ chats: ReviewChat[]; next_before: number | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(first);

  const load = useCallback(
    async (before?: number) => {
      setError(null);
      const p = new URLSearchParams();
      if (filter !== "all") p.set("filter", filter);
      if (query) p.set("q", query);
      if (before) p.set("before", String(before));
      try {
        const out = await get<{ chats: ReviewChat[]; next_before: number | null }>(hubUrl(base, `/api/review/conversations?${p}`));
        setPage((prev) => (before && prev ? { chats: [...prev.chats, ...out.chats], next_before: out.next_before } : out));
      } catch (e) {
        setError(errText(e, t.learning.loadFailed));
      }
    },
    [base, filter, query],
  );
  useEffect(() => {
    if (!open) void load();
  }, [load, open]);

  if (open) return <ChatView base={base} id={open} onBack={() => (setOpen(null), onLeave())} />;
  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap gap-1.5" role="group">
        {FILTERS.map((f) => (
          <button key={f} type="button" className="hz-chip" aria-pressed={filter === f} onClick={() => setFilter(f)} data-testid={`review-filter-${f}`}>
            {R.filters[f]}
          </button>
        ))}
      </div>
      <form className="flex gap-2" onSubmit={(e) => (e.preventDefault(), setQuery(q.trim()))}>
        <input className="hz-input flex-1 text-[13.5px]" placeholder={R.search} value={q} onChange={(e) => setQ(e.target.value)} aria-label={R.search} data-testid="review-search" />
        <Button size="sm" type="submit" data-testid="review-search-go">
          {R.searchGo}
        </Button>
      </form>
      {error && <Notice tone="error">{error}</Notice>}
      {!page && !error && <p className="text-mute">{t.loading}</p>}
      {page && page.chats.length === 0 && <p className="m-0 text-mute">{R.empty}</p>}
      {page && page.chats.length > 0 && (
        <ul className="m-0 flex list-none flex-col p-0" data-testid="review-list">
          {page.chats.map((c) => (
            <li key={c.id} className="border-b border-line last:border-0">
              <button type="button" className="hz-learn-row" onClick={() => setOpen(c.id)} data-testid="review-chat-row">
                <span className="text-[13.5px] text-ink">{c.title}</span>
                <span className="text-[12.5px] text-mute">
                  {shortName(c.owner)} · {when(c.updated_at)} · {R.messages(c.messages)}
                </span>
                {c.preview && <span className="truncate text-[12.5px] text-secondary">{c.preview}</span>}
              </button>
            </li>
          ))}
        </ul>
      )}
      {page?.next_before && (
        <Button size="sm" variant="ghost" className="self-start" onClick={() => load(page.next_before!)}>
          {R.more}
        </Button>
      )}
    </div>
  );
}

function ChatView({ base, id, onBack }: { base: string; id: string; onBack: () => void }) {
  const [chat, setChat] = useState<Chat | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    get<Chat>(hubUrl(base, `/api/review/conversations/${enc(id)}`)).then(setChat, (e) => setError(errText(e, t.learning.loadFailed)));
  }, [base, id]);
  return (
    <div className="flex flex-col gap-3" data-testid="review-chat">
      <button type="button" className="self-start text-[13px] text-secondary hover:text-ink" onClick={onBack}>
        ← {R.back}
      </button>
      {error && <Notice tone="error">{error}</Notice>}
      {chat && (
        <>
          <h3 className="m-0 text-[15px] font-medium text-ink">{chat.title}</h3>
          <p className="m-0 text-[12.5px] text-mute">
            {shortName(chat.owner)} · {R.readOnly}
          </p>
          {chat.messages.map((m) => (
            <div key={m.id} className="hz-review-msg" data-role={m.role} data-testid="review-message">
              <div className="text-[12px] text-mute">
                {m.role === "user" ? shortName(chat.owner) : t.learning.agent} · <span title={whenFull(m.at)}>{when(m.at)}</span>
                {m.failed ? ` · ${R.toolFailed}` : ""}
              </div>
              {m.role === "user" ? <p className="m-0 whitespace-pre-wrap text-[13.5px] text-ink">{m.text}</p> : <MarkdownBlock text={m.text} className="text-[13.5px] text-ink" />}
              {m.tools.length > 0 && (
                <p className="m-0 text-[12px] text-mute">
                  {m.tools.map((tl, i) => (
                    <span key={i} className={cx(tl.failed && "text-danger")}>
                      {i ? ", " : ""}
                      {humanTool(toolLabel(tl.name).tool)}
                      {tl.failed ? ` (${R.toolFailed})` : ""}
                    </span>
                  ))}
                </p>
              )}
            </div>
          ))}
        </>
      )}
    </div>
  );
}

function ReadLog({ base }: { base: string }) {
  const [rows, setRows] = useState<ReviewLogRow[] | null>(null);
  const [holders, setHolders] = useState<string[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    get<{ items: ReviewLogRow[] }>(hubUrl(base, "/api/review/log")).then((r) => setRows(r.items), (e) => setError(errText(e, t.learning.loadFailed)));
    get<{ holders: string[] }>(hubUrl(base, "/api/review/holders")).then((r) => setHolders(r.holders), () => setHolders(null));
  }, [base]);
  if (error) return <Notice tone="error">{error}</Notice>;
  if (!rows) return <p className="text-mute">{t.loading}</p>;
  return (
    <div className="flex flex-col gap-2" data-testid="review-log">
      {holders && <p className="m-0 text-[13px] text-secondary">{R.holders(holders.length ? holders.map(shortName).join(", ") : R.nobody)}</p>}
      {rows.length === 0 ? (
        <p className="m-0 text-mute">{R.logEmpty}</p>
      ) : (
        <ul className="m-0 flex list-none flex-col p-0 text-[12.5px]">
          {rows.map((r) => (
            <li key={r.id} className="flex flex-wrap gap-x-2 border-b border-line py-1.5 last:border-0" data-testid="review-log-row">
              <span className="text-mute" title={whenFull(r.at)}>{whenAt(r.at)}</span>
              <span className="text-ink">{shortName(r.reviewer)}</span>
              <span className={cx(r.action === "refused" ? "text-danger" : "text-secondary")}>{R.action[r.action] ?? r.action}</span>
              <span className="text-mute">
                {R.chats(r.conversations.length)}
                {r.messages ? ` · ${R.messages(r.messages)}` : ""}
                {r.query ? ` · ${queryText(r.query)}` : ""}
              </span>
            </li>
          ))}
        </ul>
      )}
      <Button size="sm" variant="ghost" className="self-start" onClick={() => window.open(hubUrl(base, "/api/review/log/export"), "_blank")} data-testid="review-log-export">
        {R.logExport}
      </Button>
    </div>
  );
}

/** A logged search in words: "filter:correction" reads "Corrected chats", the
 *  words searched for stay quoted. */
function queryText(q: string): string {
  const parts = q.split(" ");
  const filters = parts.filter((w) => w.startsWith("filter:")).map((w) => R.filterChats[w.slice(7)] ?? w.slice(7));
  const words = parts.filter((w) => !w.startsWith("filter:")).join(" ").trim();
  return [...filters, words ? `“${words}”` : ""].filter(Boolean).join(" · ");
}
