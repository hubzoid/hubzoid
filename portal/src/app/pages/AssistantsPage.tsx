// Settings > Assistants: how a person uses an agent from Claude Code, Codex,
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
};

type TabKey = "claude-code" | "codex" | "claude" | "other";
const TABS: { key: TabKey; label: string }[] = [
  { key: "claude-code", label: A.tabs.claudeCode },
  { key: "codex", label: A.tabs.codex },
  { key: "claude", label: A.tabs.claude },
  { key: "other", label: A.tabs.other },
];

async function copy(text: string) {
  if (await copyText(text)) toast(A.copied);
  else toast(A.copyFailed, "error");
}

/** A command to paste in a terminal, with its own Copy button. */
function Command({ text }: { text: string }) {
  return (
    <div className="mt-2 flex items-start gap-2 rounded-lg border border-line bg-code px-3 py-2.5" data-testid="assistant-command">
      <code className="min-w-0 flex-1 select-all font-mono [overflow-wrap:anywhere] text-[12.5px] leading-relaxed text-ink">{text}</code>
      <Button size="sm" variant="ghost" className="-my-1 flex-none" icon={<Copy size={13} aria-hidden />}
        aria-label={A.copyCommand} onClick={() => void copy(text)}>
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

function Allow({ remote }: { remote: boolean }) {
  return (
    <>
      {remote ? A.allowRemote : A.allowLocal} <strong className="font-semibold">{A.allowConnection}</strong>.
    </>
  );
}

function TabBody({ tab, mcp }: { tab: TabKey; mcp: McpAddress & { url: string } }) {
  const remote = !!mcp.remote;
  const hint = (text: ReactNode) => <p className="m-0 mt-4 text-[13px] leading-relaxed text-mute">{text}</p>;
  if (tab === "claude-code")
    return (
      <>
        <Steps>
          <Step n={1}>{A.addStep}<Command text={`claude mcp add --transport http --scope user ${mcp.name} ${mcp.url}`} /></Step>
          <Step n={2}>{A.claudeSignIn(mcp.name)}<Command text={`claude mcp login ${mcp.name}`} /></Step>
          <Step n={3}><Allow remote={remote} /></Step>
        </Steps>
        {hint(A.claudeCodeTry(mcp.name))}
      </>
    );
  if (tab === "codex")
    return (
      <>
        <Steps>
          <Step n={1}>{A.codexAdd}<Command text={`codex mcp add ${mcp.name} --url ${mcp.url}`} /></Step>
          <Step n={2}><Allow remote={remote} /></Step>
        </Steps>
        <p className="m-0 mt-4 text-[13px] leading-relaxed text-mute">{A.codexNoBrowser}</p>
        <Command text={`codex mcp login ${mcp.name}`} />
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
        <div role="tabpanel" id="assistant-panel" aria-labelledby={`assistant-tab-${tab}`} data-testid="assistant-panel">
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

function Off({ mcp, agentName }: { mcp: McpAddress; agentName: string }) {
  if (!mcp.manage)
    return (
      <div className="hz-card flex items-start gap-3 p-4 sm:p-5" data-testid="mcp-off">
        <Info size={18} aria-hidden className="mt-0.5 flex-none text-mute" />
        <div className="text-[13.5px] leading-relaxed">
          <div className="font-semibold text-ink">{A.offTitle(agentName)}</div>
          <div className="mt-1 text-mute">{A.offHelp}</div>
        </div>
      </div>
    );
  return (
    <div className="hz-card flex items-start gap-3 p-4 sm:p-5" data-testid="mcp-off-manage">
      <Info size={18} aria-hidden className="mt-0.5 flex-none text-mute" />
      <div className="min-w-0 flex-1 space-y-2.5 text-[13.5px] leading-relaxed">
        <div className="font-semibold text-ink">{A.offManageTitle(agentName)}</div>
        <p className="m-0 text-mute">{A.offManageHelp}</p>
        <div className="max-w-sm"><Command text="MCP_SERVER=true" /></div>
        <p className="m-0 text-mute">{A.offManageAfter(agentName)}</p>
        <a href={GUIDE} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 underline underline-offset-2">
          {A.howToSetUp} <ExternalLink size={12} aria-hidden />
        </a>
      </div>
    </div>
  );
}

export default function AssistantsPage() {
  const { agent, picker } = useAgentChoice();
  const hub = agent ? agent.hub || agent.id : "";
  const [state, setState] = useState<{ hub: string; mcp?: McpAddress; error?: string } | null>(null);

  useEffect(() => {
    if (!hub) return;
    const ctl = new AbortController();
    get<McpAddress>(`/api/hubs/${enc(hub)}/mcp`, { signal: ctl.signal })
      .then((mcp) => setState({ hub, mcp }))
      .catch((e) => {
        if (ctl.signal.aborted) return;
        setState({ hub, error: e instanceof ApiError && e.status === 404 ? A.offHelp : A.loadFailed });
      });
    return () => ctl.abort();
  }, [hub]);

  if (!agent) return <p className="text-[13px] text-mute">{A.noAgents}</p>;
  const name = displayName(agent.name);
  const mine = state?.hub === hub ? state : null; // another agent's address never stays on screen
  const mcp = mine?.mcp;
  return (
    <div className="max-w-[760px] space-y-5" data-testid="assistants-page">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        {picker}
        {mcp && (
          <span className={cx("inline-flex items-center gap-1.5 text-[13px]", mcp.enabled ? "text-success" : "text-mute")}
            data-testid="mcp-status">
            <span aria-hidden className={cx("h-[7px] w-[7px] rounded-full", mcp.enabled ? "bg-success" : "bg-mute")} />
            {mcp.enabled ? A.ready : A.notOn}
          </span>
        )}
      </div>
      {!mine ? (
        <Spinner size={16} />
      ) : mine.error ? (
        <Notice tone={mine.error === A.loadFailed ? "error" : "info"}>
          {mine.error === A.loadFailed ? mine.error : <><strong className="font-semibold">{A.offTitle(name)}</strong>{" "}{A.offHelp}</>}
        </Notice>
      ) : mcp && mcp.enabled && mcp.url ? (
        <Connect mcp={{ ...mcp, url: mcp.url }} agentName={name} />
      ) : mcp ? (
        <Off mcp={mcp} agentName={name} />
      ) : null}
    </div>
  );
}
