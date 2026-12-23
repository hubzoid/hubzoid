// Settings > Conversations: people with "Review conversations" on an agent
// read its chats, read only, to improve it. Every list, search and read is
// logged before it shows. The owner sees and exports the log. Without the
// permission this page explains it and makes no attempt (a refused attempt
// is logged too).
import { useCallback, useEffect, useState } from "react";
import { Download, Search } from "lucide-react";
import { ApiError, enc, get, hubUrl } from "../lib/api";
import { useApp } from "../lib/app-context";
import { t } from "../i18n/en";
import { By, ByAgent } from "../components/By";
import { NamesBase, useNames } from "../lib/people";
import { BackButton, Button, Notice, cx } from "../components/ui";
import { hashQuery, useAgentChoice, useAgentsLoading } from "./MemoryPage";
import { when, whenAt, whenFull, type ReviewChat, type ReviewLogRow } from "../lib/learning";
import { MarkdownBlock } from "../chat/Markdown";
import { humanTool, toolLabel } from "../chat/parts";

const R = t.review;
const FILTERS = ["all", "correction", "rating_down", "failed", "finding"] as const;
type Notice_ = { active: boolean; text: string | null; can_review: boolean; owner: boolean; admin?: boolean };
type Chat = { id: string; title: string; owner: string; messages: { id: string; role: string; text: string; at: number; failed: boolean; tools: { name: string; failed: boolean }[] }[]; note: string };

const errText = (e: unknown, fallback: string) => (e instanceof ApiError && e.hasServerMessage ? e.message : fallback);

/** ?agent= and ?id= open one chat straight away (a link from a Dreaming topic),
 *  through the same audited view. A chat is on one agent, so a link waits for the agents. */
export default function ConversationsPage() {
  return useAgentsLoading() ? <p className="text-mute">{t.loading}</p> : <Start />;
}

/** With no agent in the link, open the first one whose chats this person can
 *  read, rather than a page that only says they can't. */
function Start() {
  const agents = useApp().agents.list;
  const [start, setStart] = useState<string | null | undefined>(() => (hashQuery().get("agent") || agents.length < 2 ? null : undefined));
  useEffect(() => {
    if (start !== undefined) return;
    let gone = false;
    void (async () => {
      // An agent whose chats they can read first; owning only its read log
      // (an administrator without Read other people's chats) is the fallback.
      let owned: string | null = null;
      for (const a of agents) {
        const n = await get<Notice_>(hubUrl(a.api_base, "/api/review/notice")).catch(() => null);
        if (gone) return;
        if (n?.can_review) return setStart(a.id);
        if (n?.owner && owned === null) owned = a.id;
      }
      setStart(owned);
    })();
    return () => {
      gone = true;
    };
  }, [start, agents]);
  return start === undefined ? <p className="text-mute">{t.loading}</p> : <Conversations start={start} />;
}

function Conversations({ start }: { start: string | null }) {
  const [link, setLink] = useState(() => ({ agent: hashQuery().get("agent") ?? start, id: hashQuery().get("id") }));
  // Once another agent is picked, or the chat is closed, the link has done its work.
  const leave = (agent: string | null) => {
    setLink({ agent, id: null });
    history.replaceState(null, "", `/settings#/me/conversations${agent ? `?agent=${enc(agent)}` : ""}`);
  };
  const { base, picker, unknown, ref } = useAgentChoice(undefined, link.agent, leave);
  const [me, setMe] = useState<Notice_ | null>(null);
  const [view, setView] = useState<"chats" | "log">("chats");
  // Pressing the tab you're on goes back to its list, as the back arrow does.
  const [home, setHome] = useState(0);
  const toChats = () => {
    if (view === "chats") {
      setHome((n) => n + 1);
      if (link.id) leave(ref ?? null);
    }
    setView("chats");
  };
  useEffect(() => {
    setMe(null);
    get<Notice_>(hubUrl(base, "/api/review/notice")).then(setMe, () => setMe({ active: false, text: null, can_review: false, owner: false }));
  }, [base]);
  return (
    <ByAgent.Provider value={ref}>
    <NamesBase.Provider value={base}>
    <div className="hz-learnings flex flex-col gap-4" data-testid="conversations">
      {picker}
      {!me && <p className="text-mute">{t.loading}</p>}
      {me && !me.can_review && !me.owner && <Notice tone="info">{R.noRight}</Notice>}
      {me && (me.can_review || me.owner) && (
        <>
          {me.owner && (
            <div className="hz-learn-tabs" role="tablist" aria-label={R.title}>
              <button type="button" role="tab" aria-selected={view === "chats"} onClick={toChats}>
                {R.title}
              </button>
              <button type="button" role="tab" aria-selected={view === "log"} onClick={() => setView("log")} data-testid="review-log-tab">
                {R.logTitle}
              </button>
            </div>
          )}
          {view !== "log" && me.can_review && (
            <p className="m-0 text-[13px] text-secondary" data-testid="review-seen">{me.admin ? R.seenAdmin : R.seen}</p>
          )}
          {view === "log" ? <ReadLog base={base} /> : me.can_review ? <Chats key={base} base={base} home={home} first={unknown ? null : link.id} onLeave={() => link.id && leave(ref ?? null)} /> : <Notice tone="info">{R.noRight}</Notice>}
        </>
      )}
    </div>
    </NamesBase.Provider>
    </ByAgent.Provider>
  );
}

function Chats({ base, home, first, onLeave }: { base: string; home: number; first: string | null; onLeave: () => void }) {
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>("all");
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState<{ chats: ReviewChat[]; next_before: number | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<string | null>(first);
  useEffect(() => {
    if (home) setOpen(null);
  }, [home]);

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
      <div className="hz-agents-bar !mb-0">
        <form className="flex items-center gap-2" onSubmit={(e) => (e.preventDefault(), setQuery(q.trim()))}>
          <label className="hz-set-find hz-agents-find">
            <Search size={14} aria-hidden className="text-mute" />
            <input placeholder={R.search} value={q} onChange={(e) => setQ(e.target.value)} aria-label={R.search} data-testid="review-search" />
          </label>
          <Button size="sm" type="submit" data-testid="review-search-go">
            {R.searchGo}
          </Button>
        </form>
        <div className="hz-agents-filters flex-wrap" role="group" aria-label={R.filterLabel}>
          {FILTERS.map((f) => (
            <button key={f} type="button" aria-pressed={filter === f} onClick={() => setFilter(f)} data-testid={`review-filter-${f}`}>
              {R.filters[f]}
            </button>
          ))}
        </div>
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      {!page && !error && <p className="text-mute">{t.loading}</p>}
      {page && page.chats.length === 0 && <p className="m-0 text-mute">{R.empty}</p>}
      {page && page.chats.length > 0 && (
        <div className="hz-dream-runs" role="table" aria-label={R.title} data-testid="review-list">
          <div className="hz-chat-row is-head" role="row">
            <span role="columnheader">{R.cols.chat}</span>
            <span role="columnheader">{R.cols.who}</span>
            <span role="columnheader">{R.cols.when}</span>
            <span />
          </div>
          {page.chats.map((c) => (
            <div key={c.id} className="hz-chat-row is-link" role="row" data-testid="review-chat-row"
              onClick={(e) => !(e.target as Element).closest("a, button") && setOpen(c.id)}>
              <span role="cell" className="min-w-0">
                <span className="block truncate font-semibold text-ink" title={c.title}>{c.title}</span>
                {/* A chat with no name of its own is named by its first message: say it once. */}
                {c.preview && !sameStart(c.preview, c.title) && <span className="block truncate text-secondary">{c.preview}</span>}
                <span className="block text-[12.5px] text-mute">{R.messages(c.messages)}</span>
              </span>
              <span role="cell" className="min-w-0"><By actor={c.owner} /></span>
              <span role="cell" className="text-secondary" title={whenFull(c.updated_at)}>{when(c.updated_at)}</span>
              <span role="cell" className="flex justify-end">
                <Button size="sm" onClick={() => setOpen(c.id)} aria-label={`${R.open}: ${c.title}`} data-testid="review-chat-open">{R.open}</Button>
              </span>
            </div>
          ))}
        </div>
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
  const nameOf = useNames(base, [chat?.owner]);
  useEffect(() => {
    get<Chat>(hubUrl(base, `/api/review/conversations/${enc(id)}`)).then(setChat, (e) => setError(errText(e, t.learning.loadFailed)));
  }, [base, id]);
  return (
    <div className="flex flex-col gap-3" data-testid="review-chat">
      <div className="hz-detail-head">
        <BackButton label={R.back} onClick={onBack} testId="review-chat-back" />
        {chat && <h3 className="m-0 text-[15px] font-medium text-ink">{chat.title}</h3>}
      </div>
      {error && <Notice tone="error">{error}</Notice>}
      {chat && (
        <>
          <p className="hz-byline m-0"><By actor={chat.owner} /> <span>{R.readOnly}</span></p>
          {chat.messages.map((m) => (
            <div key={m.id} className="hz-review-msg" data-role={m.role} data-testid="review-message">
              <div className="text-[12px] text-mute">
                {m.role === "user" ? nameOf(chat.owner) : t.learning.agent} · <span title={whenFull(m.at)}>{when(m.at)}</span>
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
  const nameOf = useNames(base, holders ?? []);
  useEffect(() => {
    get<{ items: ReviewLogRow[] }>(hubUrl(base, "/api/review/log")).then((r) => setRows(r.items), (e) => setError(errText(e, t.learning.loadFailed)));
    get<{ holders: string[] }>(hubUrl(base, "/api/review/holders")).then((r) => setHolders(r.holders), () => setHolders(null));
  }, [base]);
  if (error) return <Notice tone="error">{error}</Notice>;
  if (!rows) return <p className="text-mute">{t.loading}</p>;
  return (
    <div className="flex flex-col gap-2" data-testid="review-log">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="m-0 text-[13px] text-secondary">{holders ? R.holders(holders.length ? holders.map(nameOf).join(", ") : R.nobody) : ""}</p>
        <Button size="sm" icon={<Download size={14} aria-hidden />} onClick={() => window.open(hubUrl(base, "/api/review/log/export"), "_blank")} data-testid="review-log-export">
          {R.logExport}
        </Button>
      </div>
      {rows.length === 0 ? (
        <p className="m-0 text-mute">{R.logEmpty}</p>
      ) : (
        <div className="hz-dream-runs" role="table" aria-label={R.logTitle}>
          <div className="hz-chat-row is-log is-head" role="row">
            <span role="columnheader">{R.cols.who}</span>
            <span role="columnheader">{R.cols.did}</span>
            <span role="columnheader">{R.cols.when}</span>
          </div>
          {rows.map((r) => (
            <div key={r.id} className="hz-chat-row is-log" role="row" data-testid="review-log-row">
              <span role="cell" className="min-w-0">
                <By actor={r.reviewer} />
                {r.admin && <span className="text-mute" data-testid="review-log-admin"> · {R.adminTag}</span>}
              </span>
              <span role="cell" className={cx("hz-cap min-w-0", r.action === "refused" ? "text-danger" : "text-ink")}>
                {R.action[r.action] ?? r.action} {R.chats(r.conversations.length)}
                <span className="text-mute">
                  {r.messages ? ` · ${R.messages(r.messages)}` : ""}
                  {r.query ? ` · ${queryText(r.query)}` : ""}
                </span>
              </span>
              <span role="cell" className="text-secondary" title={whenFull(r.at)}>{whenAt(r.at)}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/** Whether a preview only repeats the chat's title. */
const sameStart = (preview: string, title: string) => {
  const flat = (x: string) => x.replace(/[…\s]+/g, " ").trim().replace(/\.+$/, "").toLowerCase();
  return flat(preview).startsWith(flat(title));
};

/** A logged search in words: "filter:correction" reads "Corrected chats", the
 *  words searched for stay quoted. */
function queryText(q: string): string {
  const parts = q.split(" ");
  const filters = parts.filter((w) => w.startsWith("filter:")).map((w) => R.filterChats[w.slice(7)] ?? w.slice(7));
  const words = parts.filter((w) => !w.startsWith("filter:")).join(" ").trim();
  return [...filters, words ? `“${words}”` : ""].filter(Boolean).join(" · ");
}
