// Settings > MCP servers: how a person uses an agent from Claude Code, Codex,
// Claude or another MCP assistant. It shows the agent's real MCP address
// (GET /api/hubs/<key>/mcp, answered by that agent's own server) with short
// steps per assistant, or, when MCP is off, who can turn it on. Nothing here
// changes who may connect: the address is shown only to people MCP sign-in
// would let in, and each person still signs in as themselves.
import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { Copy, ExternalLink, Info } from "lucide-react";
import { ApiError, enc, get } from "../lib/api";
import { t } from "../i18n/en";
import { Button, Notice, Spinner, cx } from "../components/ui";
import { toast } from "../components/toast";
import { copyText } from "../components/ShareDialog";
import { displayName } from "../lib/format";
import { useApp } from "../lib/app-context";
import { useAgentChoice } from "./MemoryPage";

const A = t.assistants;
const GUIDE = "https://github.com/hubzoid/hubzoid/blob/main/docs/mcp-server.md";
const CLAUDE_CONNECTORS = "https://claude.ai/customize/connectors";

/** GET /api/hubs/<key>/mcp (hubzoid.mcp_connect_routes). */
export type McpAddress = {
  enabled: boolean;
  name: string;
  manage: boolean;
  url?: string;
  remote?: boolean;
  connections?: string;
  /** Why there is no address although MCP is on: sign-in is off and the address isn't this computer's. */
  reason?: "sign_in_off";
};

type TabKey = "claude-code" | "codex" | "claude" | "other";
const TABS: { key: TabKey; label: string }[] = [
  { key: "claude-code", label: A.tabs.claudeCode },
  { key: "codex", label: A.tabs.codex },
  { key: "claude", label: A.tabs.claude },
  { key: "other", label: A.tabs.other },
];

/** One shell argument, quoted only when it needs it (``[::1]`` would be a glob in zsh). */
function shellArg(value: string): string {
  return /^[A-Za-z0-9_@%+=:,./-]+$/.test(value) ? value : `'${value.replace(/'/g, `'\\''`)}'`;
}

async function copy(text: string) {
  if (await copyText(text)) toast(A.copied);
  else toast(A.copyFailed, "error");
}

/** A command to paste in a terminal, with its own Copy button. */
function Command({ text, label = A.copyCommand }: { text: string; label?: string }) {
  return (
    <div className="mt-2 flex items-start gap-2 rounded-lg border border-line bg-code px-3 py-2.5" data-testid="assistant-command">
      <code className="min-w-0 flex-1 select-all whitespace-pre-wrap font-mono [overflow-wrap:anywhere] text-[12.5px] leading-relaxed text-ink">{text}</code>
      <Button size="sm" variant="ghost" className="-my-1 flex-none" icon={<Copy size={13} aria-hidden />}
        aria-label={label} onClick={() => void copy(text)}>
        <span className="max-sm:hidden">{t.copy}</span>
      </Button>
    </div>
  );
}

function Steps({ children }: { children: ReactNode }) {
  return <ol className="hz-assistant-steps m-0 list-none space-y-4 p-0">{children}</ol>;
}

function Step({ n, children }: { n: number; children: ReactNode }) {
  return (
    <li className="flex gap-3 text-[13.5px] leading-relaxed text-ink">
      <span aria-hidden className="mt-px flex h-[22px] w-[22px] flex-none items-center justify-center rounded-full border border-line text-[12px] font-semibold">{n}</span>
      <div className="min-w-0 flex-1">{children}</div>
    </li>
  );
}

function Allow() {
  // Sign-in off (this computer): the owner allows it without signing in.
  const local = useApp().isLocal;
  return (
    <>
      {local ? A.allowLocal : A.allowSignIn} <strong className="font-semibold">{A.allowConnection}</strong>.
    </>
  );
}

function TabBody({ tab, mcp }: { tab: TabKey; mcp: McpAddress & { url: string } }) {
  const remote = !!mcp.remote;
  const url = shellArg(mcp.url);
  const hint = (text: ReactNode) => <p className="m-0 mt-4 text-[13px] leading-relaxed text-mute">{text}</p>;
  if (tab === "claude-code")
    return (
      <>
        <Steps>
          <Step n={1}>{A.addStep}<Command label={A.copyAdd} text={`claude mcp add --transport http --scope user ${mcp.name} ${url}`} /></Step>
          <Step n={2}>{A.claudeSignIn(mcp.name)}<Command label={A.copySignIn} text={`claude mcp login ${mcp.name}`} /></Step>
          <Step n={3}><Allow /></Step>
        </Steps>
        {hint(A.claudeCodeTry(mcp.name))}
      </>
    );
  if (tab === "codex")
    return (
      <>
        <Steps>
          <Step n={1}>{A.codexAdd}<Command label={A.copyAdd} text={`codex mcp add ${mcp.name} --url ${url}`} /></Step>
          <Step n={2}><Allow /></Step>
        </Steps>
        <p className="m-0 mt-4 text-[13px] leading-relaxed text-mute">{A.codexNoBrowser}</p>
        <Command label={A.copySignIn} text={`codex mcp login ${mcp.name}`} />
        {hint(A.codexShared)}
      </>
    );
  if (tab === "claude")
    return remote ? (
      <>
        <Steps>
          <Step n={1}>
            {A.claudeOpen}{" "}
            <a href={CLAUDE_CONNECTORS} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 underline underline-offset-2">
              {A.claudeConnectors} <ExternalLink size={12} aria-hidden />
            </a>
          </Step>
          <Step n={2}>{A.claudePaste}</Step>
          <Step n={3}>{A.claudeOAuth}</Step>
          <Step n={4}>{A.claudeAllow} <strong className="font-semibold">{A.allowConnection}</strong>.</Step>
        </Steps>
        {hint(A.claudeTeam)}
      </>
    ) : (
      <p className="m-0 text-[13.5px] leading-relaxed text-ink" data-testid="claude-local">{A.claudeLocal}</p>
    );
  return (
    <>
      <p className="m-0 text-[13.5px] leading-relaxed text-ink">{A.other}</p>
      {hint(
        <>
          {A.otherTested}{" "}
          <a href={GUIDE} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2">{A.guide}</a>
        </>,
      )}
    </>
  );
}

function Connect({ mcp, agentName }: { mcp: McpAddress & { url: string }; agentName: string }) {
  const [tab, setTab] = useState<TabKey>("claude-code");
  const refs = useRef<Record<string, HTMLButtonElement | null>>({});
  const onKey = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    e.preventDefault();
    const i = TABS.findIndex((x) => x.key === tab);
    const next = TABS[(i + (e.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length].key;
    setTab(next);
    refs.current[next]?.focus();
  };
  return (
    <div className="space-y-5">
      <section className="hz-card space-y-2.5 p-4 sm:p-5" aria-labelledby="mcp-address">
        <h3 id="mcp-address" className="m-0 text-[14px] font-semibold text-ink">{A.address}</h3>
        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <input
            readOnly
            aria-label={A.addressLabel}
            value={mcp.url}
            onFocus={(e) => e.currentTarget.select()}
            className="hz-input min-w-0 flex-1 bg-sunken font-mono text-[13px]"
            data-testid="mcp-address"
          />
          <Button icon={<Copy size={14} aria-hidden />} aria-label={A.copyAddress} onClick={() => void copy(mcp.url)}>
            {t.copy}
          </Button>
        </div>
        <p className="m-0 text-[13px] leading-relaxed text-mute">{mcp.remote ? A.sameForEveryone : A.onThisComputer}</p>
      </section>

      <section className="hz-card px-4 pb-5 pt-1 sm:px-5" aria-label={A.howToConnect}>
        <div className="hz-tabs hz-assistant-tabs mb-4 flex w-full" role="tablist" aria-label={A.howToConnect}>
          {TABS.map((x) => (
            <button
              key={x.key}
              ref={(el) => { refs.current[x.key] = el; }}
              type="button"
              role="tab"
              id={`assistant-tab-${x.key}`}
              aria-controls="assistant-panel"
              aria-selected={tab === x.key}
              tabIndex={tab === x.key ? 0 : -1}
              onClick={() => setTab(x.key)}
              onKeyDown={onKey}
            >
              {x.label}
            </button>
          ))}
        </div>
        <div role="tabpanel" tabIndex={0} id="assistant-panel" className="rounded-md" aria-labelledby={`assistant-tab-${tab}`} data-testid="assistant-panel">
          <TabBody tab={tab} mcp={mcp} />
        </div>
      </section>

      {mcp.connections && (
        <div className="flex items-center gap-3 border-t border-line-soft pt-4">
          <div className="min-w-0 flex-1">
            <div className="text-[13.5px] font-semibold text-ink">{A.connectedTitle}</div>
            <div className="text-[13px] text-mute">{A.connectedHelp(agentName)}</div>
          </div>
          <a className="hz-btn hz-btn-secondary flex-none no-underline" href={mcp.connections} target="_blank" rel="noopener noreferrer"
            data-testid="mcp-connections">
            {A.manage}
          </a>
        </div>
      )}
    </div>
  );
}

function OffCard({ testId, title, children }: { testId: string; title: string; children?: ReactNode }) {
  return (
    <div className="hz-card flex items-start gap-3 p-4 sm:p-5" data-testid={testId}>
      <Info size={18} aria-hidden className="mt-0.5 flex-none text-mute" />
      <div className="flex min-w-0 flex-1 flex-col items-start gap-2.5 text-[13.5px] leading-relaxed">
        <div className="font-semibold text-ink">{title}</div>
        {children}
      </div>
    </div>
  );
}

const guideLink = (
  <a href={GUIDE} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 underline underline-offset-2">
    {A.howToSetUp} <ExternalLink size={12} aria-hidden />
  </a>
);

function Off({ mcp, agentName }: { mcp: McpAddress; agentName: string }) {
  if (mcp.reason === "sign_in_off")
    return (
      <OffCard testId="mcp-sign-in-off" title={A.signInOffTitle}>
        <p className="m-0 text-mute">{mcp.manage ? A.signInOffManage : A.signInOffHelp}</p>
        {mcp.manage && guideLink}
      </OffCard>
    );
  if (!mcp.manage)
    return (
      <OffCard testId="mcp-off" title={A.offTitle(agentName)}>
        <p className="m-0 text-mute">{A.offHelp}</p>
      </OffCard>
    );
  return (
    <OffCard testId="mcp-off-manage" title={A.offManageTitle(agentName)}>
      <p className="m-0 text-mute">{A.offManageHelp}</p>
      <div className="w-full max-w-xl"><Command label={A.copyLines} text={"MCP_SERVER=true\nMCP_PUBLIC_URL=https://your-domain.example/mcp"} /></div>
      <p className="m-0 text-mute">{A.offManageAddress}</p>
      <p className="m-0 text-mute">{A.offManageAfter(agentName)}</p>
      {guideLink}
    </OffCard>
  );
}

/** One agent's address, loaded for it alone: keyed by the agent, so switching
 *  never shows another answer, even an older one for the same agent. */
function AgentAddress({ hub, agentName }: { hub: string; agentName: string }) {
  const [state, setState] = useState<{ mcp?: McpAddress; error?: "gone" | "failed" } | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    get<McpAddress>(`/api/hubs/${enc(hub)}/mcp`, { signal: ctl.signal })
      .then((mcp) => !ctl.signal.aborted && setState({ mcp }))
      .catch((e) => {
        if (ctl.signal.aborted) return;
        setState({ error: e instanceof ApiError && e.status === 404 ? "gone" : "failed" });
      });
    return () => ctl.abort();
  }, [hub]);
  const mcp = state?.mcp;
  return (
    <>
      {mcp && (
        <span className={cx("inline-flex items-center gap-1.5 text-[13px]", mcp.enabled ? "text-success" : "text-mute")}
          data-testid="mcp-status">
          <span aria-hidden className={cx("h-[7px] w-[7px] rounded-full", mcp.enabled ? "bg-success" : "bg-mute")} />
          {mcp.enabled ? A.ready : A.notOn}
        </span>
      )}
      <div className="w-full">
        {!state ? (
          <Spinner size={16} />
        ) : state.error === "gone" ? (
          <Notice tone="info">{A.gone}</Notice>
        ) : state.error ? (
          <Notice tone="error">{A.loadFailed}</Notice>
        ) : mcp && mcp.enabled && mcp.url ? (
          <Connect mcp={{ ...mcp, url: mcp.url }} agentName={agentName} />
        ) : mcp ? (
          <Off mcp={mcp} agentName={agentName} />
        ) : null}
      </div>
    </>
  );
}

export default function AssistantsPage() {
  const app = useApp();
  const { agent, picker } = useAgentChoice();
  if (!agent) {
    if (app.agents.status === "loading") return <Spinner size={16} />;
    if (app.agents.status === "error")
      return <Notice tone="error" action={<Button size="sm" onClick={app.agents.reload}>{t.retry}</Button>}>{A.agentsFailed}</Notice>;
    return <p className="m-0 text-[13px] text-mute">{A.noAgents}</p>;
  }
  const hub = agent.hub || agent.id;
  return (
    <div className="flex max-w-[760px] flex-wrap items-center gap-x-3 gap-y-5" data-testid="assistants-page">
      {picker}
      <AgentAddress key={hub} hub={hub} agentName={displayName(agent.name)} />
    </div>
  );
}
