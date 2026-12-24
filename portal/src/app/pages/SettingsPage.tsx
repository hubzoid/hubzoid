// One Settings page for everything personal and, for people who manage the
// deployment, everything about the team: a section list on the left and the
// section on the right, inside the chat shell. Personal sections are the chat
// app's own (Sources among them); team sections show the management screens
// (agents, people, activity, schedules, chat defaults, brand, health) without
// their own navigation, and Agent instructions for administrators. The URL
// hash names the section, so links and Back work.
import { lazyChunk } from "../../lib/lazyChunk";
import { Suspense, useEffect, useRef, useState, type ReactNode } from "react";
import {
  Activity,
  ArrowLeft,
  Bell,
  BookOpen,
  Bot,
  Brain,
  CalendarClock,
  Database,
  FilePen,
  HeartPulse,
  Building2,
  Gauge,
  LogOut,
  MessageSquare,
  Palette,
  Plug,
  Search,
  SlidersHorizontal,
  SquareTerminal,
  ShieldCheck,
  Sparkles,
  Star,
  UserRound,
  UsersRound,
  X,
  GraduationCap,
  MessagesSquare,
} from "lucide-react";
import { t } from "../i18n/en";
import { get, hubUrl, post } from "../lib/api";
import { clearDeviceCache } from "../lib/devices";
import { useApp } from "../lib/app-context";
import { navigate } from "../lib/router";
import { REPO, starAllowed, useStar } from "../lib/star";
import { Button, PageSpinner, cx } from "../components/ui";
import { toast } from "../components/toast";
import { AppearanceForm, DataForm, NotificationsForm, PasswordForm, ProfileForm } from "./AccountPage";
import { InSettings, Section } from "./SettingsFrame";
import { PageErrorBoundary } from "../components/ErrorBoundary";
import { MyAccess } from "../components/MyAccess";
import { useEditing } from "../lib/editing";
import { UnderTabs, useUnderTabs } from "../../lib/underTabs";

const ConnectionsPage = lazyChunk(() => import("./ConnectionsPage"));
const SourcesPage = lazyChunk(() => import("./SourcesPage"));
const SecurityPage = lazyChunk(() => import("./SecurityPage"));
const SignInSettings = lazyChunk(() => import("./SignInSettings"));
const ConsoleEmbed = lazyChunk(() => import("../../ConsoleEmbed"));
const HubChangesPage = lazyChunk(() => import("./HubChangesPage"));
const MemoryPage = lazyChunk(() => import("./MemoryPage"));
const LearningsPage = lazyChunk(() => import("./LearningsPage"));
const ConversationsPage = lazyChunk(() => import("./ConversationsPage"));
const AssistantsPage = lazyChunk(() => import("./AssistantsPage"));

type Key =
  | "profile"
  | "security"
  | "appearance"
  | "notifications"
  | "connections"
  | "assistants"
  | "sources"
  | "data"
  | "memory"
  | "learnings"
  | "conversations"
  | "my-schedules"
  | "proposals"
  | "agents"
  | "runs"
  | "activity"
  | "schedules"
  | "people"
  | "budgets"
  | "chat"
  | "brand"
  | "signin"
  | "health"
  | "advanced";

/** `team`: people who manage at least one agent; `admin`: organization
 *  administrators only. `local`: also shown in local mode (sign-in off). */
type Item = { key: Key; label: string; icon: ReactNode; hash: string; team?: boolean; admin?: boolean; local?: boolean; keywords?: string };

const S = t.settingsPage;
const ITEMS: Item[] = [
  { key: "profile", label: S.profile, icon: <UserRound size={16} aria-hidden />, hash: "/me/profile", local: true, keywords: "name password sign out email" },
  { key: "security", label: S.security, icon: <ShieldCheck size={16} aria-hidden />, hash: "/me/security", keywords: "password two-step mfa authenticator devices sessions api keys sign out" },
  { key: "appearance", label: S.appearance, icon: <Palette size={16} aria-hidden />, hash: "/me/appearance", local: true, keywords: "theme dark light text size spacing time zone" },
  { key: "notifications", label: S.notifications, icon: <Bell size={16} aria-hidden />, hash: "/me/notifications", local: true, keywords: "alerts sound desktop" },
  { key: "data", label: S.data, icon: <Database size={16} aria-hidden />, hash: "/me/data", local: true, keywords: "import export archive delete" },
  { key: "connections", label: S.connectedAccounts, icon: <Plug size={16} aria-hidden />, hash: "/me/connections", local: true, keywords: "accounts github google sign in connections" },
  { key: "assistants", label: S.assistants, icon: <SquareTerminal size={16} aria-hidden />, hash: "/me/assistants", local: true, keywords: "mcp claude code codex cursor chatgpt connector assistant address" },
  { key: "sources", label: S.sources, icon: <BookOpen size={16} aria-hidden />, hash: "/me/sources", local: true, keywords: "collections documents knowledge files web pages citations" },
  { key: "memory", label: t.memory.title, icon: <Brain size={16} aria-hidden />, hash: "/me/memory", local: true, keywords: "remember notes personal forget" },
  { key: "learnings", label: t.learning.title, icon: <GraduationCap size={16} aria-hidden />, hash: "/me/learnings", local: true, keywords: "learnings review suggest approve dreaming corrections switches publish history team knowledge" },
  { key: "conversations", label: t.review.title, icon: <MessagesSquare size={16} aria-hidden />, hash: "/me/conversations", local: true, keywords: "review chats conversations read log reviewers" },
  { key: "my-schedules", label: S.mySchedules, icon: <CalendarClock size={16} aria-hidden />, hash: "/me/schedules", local: true, keywords: "reports timetable repeat" },
  { key: "proposals", label: S.myProposals, icon: <FilePen size={16} aria-hidden />, hash: "/me/proposals", local: true, keywords: "proposals review knowledge instructions changes beta" },
  { key: "agents", label: S.agents, icon: <Bot size={16} aria-hidden />, hash: "/agents", team: true, local: true, keywords: "instructions access connectors workflows evals feedback configuration work" },
  { key: "runs", label: S.runs, icon: <Activity size={16} aria-hidden />, hash: "/runs", team: true, local: true, keywords: "runs failed workflow history" },
  { key: "activity", label: S.auditLog, icon: <Activity size={16} aria-hidden />, hash: "/activity", team: true, local: true, keywords: "audit access changes tool decisions" },
  { key: "schedules", label: S.teamSchedules, icon: <CalendarClock size={16} aria-hidden />, hash: "/schedules", team: true, keywords: "everyone reports timetable" },
  { key: "people", label: S.people, icon: <UsersRound size={16} aria-hidden />, hash: "/people", team: true, keywords: "invite access roles members" },
  { key: "budgets", label: S.usage, icon: <Gauge size={16} aria-hidden />, hash: "/usage", team: true, admin: true, local: true, keywords: "budget tokens cost limits usage spending" },
  { key: "chat", label: S.chatDefaults, icon: <MessageSquare size={16} aria-hidden />, hash: "/settings/chat", team: true, admin: true, local: true, keywords: "defaults models web search theme" },
  { key: "brand", label: S.brand, icon: <Sparkles size={16} aria-hidden />, hash: "/settings/appearance", team: true, admin: true, local: true, keywords: "logo colours colors name" },
  { key: "signin", label: S.signIn, icon: <ShieldCheck size={16} aria-hidden />, hash: "/settings/sign-in", team: true, admin: true, keywords: "two-step mfa saml scim okta entra company directory single sign-on sso" },
  { key: "health", label: S.health, icon: <HeartPulse size={16} aria-hidden />, hash: "/diagnostics", team: true, admin: true, local: true, keywords: "diagnostics support checks" },
  { key: "advanced", label: S.advanced, icon: <SlidersHorizontal size={16} aria-hidden />, hash: "/settings/admin", team: true, admin: true, local: true, keywords: "admin.yaml advanced deployment settings plan apply" },
];

type Tab = { key: Key; label: string };
type Group = { id: string; label: string; icon: ReactNode; members: Key[]; tabs?: Tab[]; manage?: boolean };

/** The Settings nav (HUB-140 settings plan): Personal for everyone, then
 *  Manage for people who manage an agent. Each page lives in one place; a
 *  group with several pages shows them as tabs. */
const GROUPS: Group[] = [
  { id: "account", label: S.account, icon: <UserRound size={16} aria-hidden />,
    members: ["profile", "security", "appearance", "notifications", "data"],
    tabs: [
      { key: "profile", label: S.profile },
      { key: "security", label: S.security },
      { key: "appearance", label: S.appearance },
      { key: "notifications", label: S.notifications },
      { key: "data", label: S.data },
    ] },
  { id: "connections", label: S.connectedAccounts, icon: <Plug size={16} aria-hidden />, members: ["connections"] },
  { id: "assistants", label: S.assistants, icon: <SquareTerminal size={16} aria-hidden />, members: ["assistants"] },
  { id: "sources", label: S.sources, icon: <BookOpen size={16} aria-hidden />, members: ["sources"] },
  { id: "memory", label: t.memory.title, icon: <Brain size={16} aria-hidden />, members: ["memory"] },
  { id: "learnings", label: t.learning.title, icon: <GraduationCap size={16} aria-hidden />, members: ["learnings"] },
  { id: "conversations", label: t.review.title, icon: <MessagesSquare size={16} aria-hidden />, members: ["conversations"] },
  { id: "my-schedules", label: S.mySchedules, icon: <CalendarClock size={16} aria-hidden />, members: ["my-schedules"] },
  { id: "proposals", label: S.myProposals, icon: <FilePen size={16} aria-hidden />, members: ["proposals"] },
  { id: "agents", label: S.agents, icon: <Bot size={16} aria-hidden />, members: ["agents"], manage: true },
  { id: "activity", label: S.activity, icon: <Activity size={16} aria-hidden />, members: ["runs", "activity"], manage: true,
    tabs: [{ key: "runs", label: S.runs }, { key: "activity", label: S.auditLog }] },
  { id: "schedules", label: S.teamSchedules, icon: <CalendarClock size={16} aria-hidden />, members: ["schedules"], manage: true },
  { id: "people", label: S.people, icon: <UsersRound size={16} aria-hidden />, members: ["people"], manage: true },
  { id: "usage", label: S.usage, icon: <Gauge size={16} aria-hidden />, members: ["budgets"], manage: true },
  { id: "organization", label: S.organization, icon: <Building2 size={16} aria-hidden />, manage: true,
    members: ["chat", "brand", "signin", "health", "advanced"],
    tabs: [
      { key: "chat", label: S.chatDefaults },
      { key: "brand", label: S.brand },
      { key: "signin", label: S.signIn },
      { key: "health", label: S.health },
      { key: "advanced", label: S.advanced },
    ] },
];

/** Old Settings addresses and where they live now (HUB-140 settings plan).
 *  Each keeps what it pointed at: an agent, an item, a filter. */
export function movedTo(hash: string): string | null {
  const raw = hash.replace(/^#/, "");
  const [path, query = ""] = raw.split("?");
  const parts = path.split("/").filter(Boolean);
  const q = new URLSearchParams(query);
  const hub = q.get("hub") || q.get("agent");
  const [a, b, c, d] = parts;
  if (a === "work") return b && c ? `/agents/${b}/work/${c}` : "/agents";
  if (a === "sandboxes") return hub ? `/agents/${encodeURIComponent(hub)}/sandboxes` : "/agents";
  if (a === "workspace") return hub ? `/agents/${encodeURIComponent(hub)}/instructions` : "/agents";
  if (a === "workflow-access") return hub ? `/agents/${encodeURIComponent(hub)}/permissions` : "/agents";
  if (a === "hub-changes") return hub ? `/agents/${encodeURIComponent(hub)}/changes${query ? `?${query}` : ""}` : `/me/proposals${query ? `?${query}` : ""}`;
  if (a === "me" && b === "work") return `inbox:${c && d ? `?tab=work&hub=${c}&item=${d}` : "?tab=work"}`;
  if (a === "settings" && b === "parity") return "/settings/chat";
  if (a === "home" || a === "connectors") return "/agents";
  if (a === "budgets") return "/usage";
  if (a === "schedules" && (q.get("view") === "mine" || q.get("view") === "reports")) return "/me/schedules";
  return null;
}

/** Which section a hash shows. */
function keyFor(hash: string): Key | null {
  const path = hash.replace(/^#/, "").split("?")[0];
  const [a, b] = path.split("/").filter(Boolean);
  if (a === "me") return (ITEMS.find((i) => i.hash === `/me/${b}`)?.key as Key) ?? "profile";
  if (a === "agents") return "agents";
  if (a === "people" || a === "confirm") return "people";
  if (a === "runs") return "runs";
  if (a === "activity") return "activity";
  if (a === "schedules") return "schedules";
  if (a === "usage") return "budgets";
  if (a === "diagnostics") return "health";
  if (a === "settings")
    return b === "appearance" ? "brand" : b === "sign-in" ? "signin" : b === "admin" ? "advanced" : "chat";
  return null;
}

function useHash(): string {
  const [hash, setHash] = useState(() => location.hash);
  useEffect(() => {
    const on = () => setHash(location.hash);
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return hash;
}

function go(hash: string) {
  if (location.hash === `#${hash}`) return;
  location.hash = hash;
}

/** Whether this person may read chats on any agent, so Conversations shows only for them.
 *  Asked once per session; until it answers the item stays, so it never flickers away for a reviewer. */
const readsChats = new Map<string, boolean>();
function useReadsChats(bases: string[]): boolean | undefined {
  // "" is a real address (one agent served at the root), so the list is kept whole.
  const key = JSON.stringify(bases);
  const [known, setKnown] = useState<{ key: string; value: boolean } | null>(null);
  useEffect(() => {
    if (readsChats.has(key) || !bases.length) return;
    let live = true;
    void Promise.all(bases.map((b) => get<{ can_review?: boolean; owner?: boolean }>(hubUrl(b, "/api/review/notice")).catch(() => null))).then((all) => {
      // A failed check keeps the item: hiding it from a reviewer is worse than showing a note.
      const value = all.some((n) => !n || n.can_review || n.owner);
      readsChats.set(key, value);
      if (live) setKnown({ key, value });
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` stands for `bases`
  }, [key]);
  return readsChats.get(key) ?? (known?.key === key ? known.value : undefined);
}

export default function SettingsPage({ section }: { section: string | null }) {
  const app = useApp();
  const hash = useHash();
  const team = app.isAdmin || !!app.user?.console;
  const editing = useEditing();
  const chats = useReadsChats(app.isLocal ? [] : app.agents.list.map((a) => a.api_base ?? ""));
  // My proposals: someone who doesn't manage an agent but may propose shared
  // changes, only while in-app editing (Beta) is on. Managers review on the agent.
  const visible = (i: Item) => (i.key === "proposals" ? editing.editable && !team && !!app.user?.hub_changes
    : i.key === "conversations" ? chats !== false
    : i.admin ? app.isAdmin : i.team ? team : true);
  // On a laptop (sign-in off) there are no accounts, people or sign-in rules.
  const items = ITEMS.filter(visible).filter((i) => !app.isLocal || i.local);
  const [query, setQuery] = useState("");
  // An old address (a bookmark, a link in an email) opens where the page lives now.
  useEffect(() => {
    let to = movedTo(location.hash);
    if (!to) return;
    // An old review link without its agent: someone who reviews on the agents
    // (and has no My proposals) goes to the agents list, not their profile.
    if (to.startsWith("/me/proposals") && !items.some((i) => i.key === "proposals") && team) to = "/agents";
    if (to.startsWith("inbox:")) navigate(`/inbox${to.slice("inbox:".length)}`, { replace: true });
    else {
      history.replaceState(null, "", `/settings#${to}`);
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    }
  }, [hash]);
  // ?section= (from links elsewhere in the app) becomes the hash. An old
  // address is the effect above's: it may already have left Settings (a work
  // item opens in the Inbox), so this must not send it back to a section.
  useEffect(() => {
    if (movedTo(hash)) return;
    const fromQuery = section && items.find((i) => i.key === section);
    if (fromQuery) {
      history.replaceState(null, "", `/settings#${fromQuery.hash}`);
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    } else if (!keyFor(location.hash)) {
      // A narrow screen starts on the list of sections; a wide one on the first.
      if (window.innerWidth >= 768) history.replaceState(null, "", `/settings#${items[0].hash}`);
      window.dispatchEvent(new HashChangeEvent("hashchange"));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [section]);
  const active = keyFor(hash);
  const current = items.find((i) => i.key === active) ?? null;
  // An address this person has no section for (an old link, a typo) opens the
  // first section on a wide screen rather than an empty pane. The team's
  // schedules, for someone who doesn't manage the deployment, are their own.
  useEffect(() => {
    if (current || !hash || movedTo(hash)) return;
    const own = active === "schedules" && items.some((i) => i.key === "my-schedules");
    if (!own && window.innerWidth < 768) return;
    history.replaceState(null, "", `/settings#${own ? "/me/schedules" : items[0].hash}`);
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hash, current]);
  useEffect(() => {
    document.title = `${current ? current.label : t.account.settings} · ${app.brandName}`;
  }, [current, app.brandName]);

  // The nav is a few big destinations; each holds its sections as tabs (a
  // nested view) instead of one page per section.
  const groups = GROUPS
    .map((g) => ({ ...g, members: g.members.filter((k) => items.some((i) => i.key === k)) }))
    .filter((g) => g.members.length > 0);
  const groupOf = (key: Key | null) => (key ? groups.find((g) => g.members.includes(key)) : undefined);
  const activeGroup = groupOf(active);
  const tabs = (activeGroup?.tabs ?? [])
    .filter((tab) => items.some((i) => i.key === tab.key))
    .map((tab) => ({ ...tab, item: items.find((i) => i.key === tab.key)! }));
  const activeTab = tabs.find((tab) => tab.key === active);
  const q = query.trim().toLowerCase();
  // Search finds a group by its own name (Account, Organization) as well as
  // the pages in it; a page inside a group says which (founder review).
  const groupMatches = q ? groups.filter((g) => g.label.toLowerCase().includes(q)) : [];
  const matches = q ? items.filter((i) => !groupMatches.some((g) => g.members[0] === i.key)
    && `${i.label} ${i.keywords ?? ""}`.toLowerCase().includes(q)) : [];
  const shownLabel = (i: Item) => {
    const g = groupOf(i.key);
    return g && g.members.length > 1 && g.label !== i.label ? `${g.label} › ${i.label}` : i.label;
  };
  const link = (target: string, label: ReactNode, current: boolean, className = "hz-nav", icon?: ReactNode, extra?: ReactNode) => (
    <a
      href={`/settings#${target}`}
      onClick={(e) => {
        e.preventDefault();
        go(target);
      }}
      className={className}
      aria-current={current ? "page" : undefined}
    >
      {icon}
      <span className="min-w-0 flex-1 truncate">{label}</span>
      {extra}
    </a>
  );
  const groupLink = (g: (typeof groups)[number]) => {
    const first = items.find((i) => i.key === g.members[0])!;
    const current = activeGroup?.id === g.id;
    return (
      <div key={g.id} className="hz-set-big-wrap">
        {link(first.hash, g.label, current, cx("hz-nav", g.manage && "hz-set-big"), g.icon,
          undefined)}
      </div>
    );
  };

  return (
    <InSettings.Provider value>
      <div className="flex min-h-0 flex-1 flex-col">
        <div className="min-h-0 flex-1 overflow-y-auto" data-testid="settings">
          <div className={cx("hz-set", !current && "is-index")}>
            <nav className="hz-set-nav" aria-label={S.sections}>
              <button type="button" className="hz-set-backlink" onClick={() => navigate("/")}>
                <ArrowLeft size={16} aria-hidden />
                {S.backToChat}
              </button>
              <h1 className="hz-set-title">{t.account.settings}</h1>
              <label className="hz-set-find">
                <Search size={14} aria-hidden className="text-mute" />
                <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={S.search} aria-label={S.search} />
              </label>
              {q ? (
                <>
                  {groupMatches.map((g) => {
                    const first = items.find((i) => i.key === g.members[0])!;
                    return link(first.hash, g.label, activeGroup?.id === g.id, "hz-nav", g.icon);
                  })}
                  {matches.map((i) => link(i.hash, shownLabel(i), active === i.key, "hz-nav", i.icon))}
                  {matches.length === 0 && groupMatches.length === 0 && <p className="text-mute px-2">{S.noMatches(query)}</p>}
                </>
              ) : (
                <>
                  <div className="hz-set-group">{S.personalGroup}</div>
                  {groups.filter((g) => !g.manage).map(groupLink)}
                  {groups.some((g) => g.manage) && (
                    <>
                      <div className="hz-set-group">{S.manageGroup}</div>
                      <div className="hz-set-bigs">{groups.filter((g) => g.manage).map(groupLink)}</div>
                    </>
                  )}
                </>
              )}
              <About />
            </nav>
            <main className={cx("hz-set-main", active === "chat" && "hz-set-chat", tabs.length > 1 && "is-grouped")} aria-label={current?.label}
              data-group={activeGroup?.id}>
              <button type="button" className="hz-set-back" onClick={() => {
                  history.replaceState(null, "", "/settings");
                  window.dispatchEvent(new HashChangeEvent("hashchange"));
                }}>
                <ArrowLeft size={14} aria-hidden />
                {t.account.settings}
              </button>
              {activeGroup && tabs.length > 1 && (
                <div className="hz-set-grouphead">
                  <h1>{activeGroup.label}</h1>
                </div>
              )}
              {tabs.length > 1 && (
                <nav className="hz-preference-tabs" aria-label={activeGroup?.label}>
                  {tabs.map((tab) => (
                    <a key={tab.key} href={`/settings#${tab.item.hash}`} aria-current={activeTab?.key === tab.key ? "page" : undefined}
                      onClick={(e) => { e.preventDefault(); go(tab.item.hash); }}>{tab.label}</a>
                  ))}
                </nav>
              )}
              {/* A section that fails shows its own error; another section works again. */}
              {current && (
                <UnderTabs.Provider value={tabs.length > 1}>
                  <PageErrorBoundary resetKey={current.key}><SectionBody item={current} /></PageErrorBoundary>
                </UnderTabs.Provider>
              )}
            </main>
          </div>
        </div>
      </div>
    </InSettings.Provider>
  );
}

function Heading({ title, lede }: { title: string; lede?: string }) {
  if (useUnderTabs()) return null;   // the tab already names it
  return (
    <div className="hz-set-head">
      <h2>{title}</h2>
      {lede && <p>{lede}</p>}
    </div>
  );
}

function SectionBody({ item }: { item: Item }) {
  const app = useApp();
  if (item.key === "signin")
    return (
      <>
        <Heading title={S.signIn} lede={S.signInLede} />
        <Suspense fallback={<PageSpinner />}>
          <SignInSettings />
        </Suspense>
      </>
    );
  if (item.key === "proposals")
    return (
      <Suspense fallback={<PageSpinner />}>
        <HubChangesPage />
      </Suspense>
    );
  if (item.team)
    return (
      <Suspense fallback={<PageSpinner />}>
        <ConsoleEmbed />
      </Suspense>
    );
  switch (item.key) {
    case "profile":
      return (
        <>
          <Heading title={S.profile} lede={S.profileLede} />
          {app.isLocal ? (
            <p className="m-0 max-w-[65ch] text-[0.9286rem] text-mute">{t.account.localNote}</p>
          ) : (
            <>
              <Section title={t.account.profile} description={t.account.profileHelp}>
                <ProfileForm />
              </Section>
              {/* Near the top, so it shows without scrolling (founder review). */}
              <Section title={t.account.session} description={t.account.sessionHelp}>
                <SignOut />
              </Section>
              {/* Only someone who signs in with a Hubzoid password has one to change:
                  a Google or company sign-in has none (founder review, HUB-140). */}
              {app.user?.has_password && app.user?.password_enabled !== false ? (
                <Section title={t.account.password} description={t.account.passwordHelp}>
                  <PasswordForm />
                </Section>
              ) : (
                <Section title={t.account.password}>
                  <p className="m-0 text-[0.9286rem] text-mute">{t.account.noPassword(app.user?.method)}</p>
                </Section>
              )}
            </>
          )}
          <Section title={t.myAccess.title} description={t.myAccess.help}>
            <MyAccess />
          </Section>
        </>
      );
    case "security":
      return (
        <>
          <Heading title={S.security} lede={t.security.lede} />
          <Suspense fallback={<PageSpinner />}>
            <SecurityPage />
          </Suspense>
        </>
      );
    case "appearance":
      return (
        <>
          <Heading title={S.appearance} lede={t.account.appearanceHelp} />
          <AppearanceForm />
        </>
      );
    case "notifications":
      return (
        <>
          <Heading title={S.notifications} lede={t.notices.help} />
          <NotificationsForm />
        </>
      );
    case "connections": {
      const note = new URLSearchParams(location.hash.split("?")[1] ?? ""); // what the sign-in at the other service came back with
      return (
        <>
          <Heading title={S.connectedAccounts} lede={S.connectionsLede} />
          <Suspense fallback={<PageSpinner />}>
            <ConnectionsPage connected={note.get("connected")} connector={note.get("connector")} error={note.get("error")} />
          </Suspense>
        </>
      );
    }
    case "assistants":
      return (
        <>
          <Heading title={t.assistants.title} lede={t.assistants.lede} />
          <Suspense fallback={<PageSpinner />}>
            <AssistantsPage />
          </Suspense>
        </>
      );
    case "sources":
      return (
        <Suspense fallback={<PageSpinner />}>
          <SourcesPage />
        </Suspense>
      );
    case "data":
      return (
        <>
          <Heading title={S.data} lede={t.data.help} />
          <DataForm />
        </>
      );
    case "memory":
      return (
        <>
          <Heading title={t.memory.title} lede={t.memory.lede} />
          <Suspense fallback={<PageSpinner />}>
            <MemoryPage />
          </Suspense>
        </>
      );
    case "learnings":
      return (
        <>
          <Heading title={t.learning.title} lede={t.learning.lede} />
          <Suspense fallback={<PageSpinner />}>
            <LearningsPage />
          </Suspense>
        </>
      );
    case "conversations":
      return (
        <>
          <Heading title={t.review.title} lede={t.review.lede} />
          <Suspense fallback={<PageSpinner />}>
            <ConversationsPage />
          </Suspense>
        </>
      );
    case "my-schedules":
      return (
        <>
          <Heading title={S.mySchedules} lede={S.schedulesLede} />
          <Suspense fallback={<PageSpinner />}>
            <ConsoleEmbed personal="schedules" />
          </Suspense>
        </>
      );
    default:
      return null;
  }
}

/** For people who manage the deployment: the Hubzoid version, and a quiet
 *  invitation to star the project (lib/star.ts: X hides it for a week, then
 *  for good; it warms once after a first useful answer).
 *  `hidden_features: [github_star]` in the brand hides it for all. */
function About() {
  const app = useApp();
  const version = app.user?.version;
  const allowed = starAllowed(version, app.branding.manifest?.presentation?.hidden_features);
  const star = useStar(app.user?.id);
  const show = allowed && star.visible;
  const [glow, setGlow] = useState(false);
  const starRef = useRef<HTMLDivElement>(null);
  const glowDue = show && star.shouldGlow;
  useEffect(() => {
    // Spent only once it is on screen: on a phone the section list can be
    // hidden while a section is open.
    const el = starRef.current;
    if (!glowDue || !el || typeof IntersectionObserver === "undefined") return;
    const seen = new IntersectionObserver((entries) => {
      if (!entries.some((e) => e.isIntersecting)) return;
      seen.disconnect();
      setGlow(true);
      star.markGlowed();
    });
    seen.observe(el);
    return () => seen.disconnect();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [glowDue]);
  if (!version) return null;
  const hideLabel = star.finalDismiss ? S.hideStarForGood : S.hideStarForNow;
  return (
    <div className="hz-set-about">
      {show && (
        <div ref={starRef} className={glow && !star.state.clicked ? "hz-set-star is-glowing" : "hz-set-star"} data-testid="settings-star">
          <a href={REPO} target="_blank" rel="noreferrer" onClick={() => star.markClicked()}>
            <span className="hz-set-star-icon">
              <Star size={13} aria-hidden />
            </span>
            {S.star}
          </a>
          <button type="button" aria-label={hideLabel} title={hideLabel} onClick={() => star.dismiss()}>
            <X size={12} aria-hidden />
          </button>
        </div>
      )}
      <a className="hz-set-version" href={`${REPO}/releases/tag/v${version}`} target="_blank" rel="noreferrer">
        {S.version(version)}
      </a>
    </div>
  );
}

function SignOut() {
  const [busy, setBusy] = useState(false);
  return (
    <Button
      icon={<LogOut size={14} aria-hidden />}
      loading={busy}
      onClick={async () => {
        setBusy(true);
        try {
          await post("/api/auth/logout", undefined, { quiet401: true });
          clearDeviceCache();
          location.assign("/auth");
        } catch (err) {
          setBusy(false);
          if ((err as { status?: number })?.status === 401) location.assign("/auth");
          else toast(t.account.signOutFailed, "error");
        }
      }}
    >
      {busy ? t.account.signingOut : t.account.signOut}
    </Button>
  );
}
