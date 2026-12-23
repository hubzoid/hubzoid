import type { ReactNode } from "react";
import {
  Alert,
  Avatar,
  Button,
  Result,
  Skeleton,
  Space,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { ShieldCheck, Sparkle, UserRound, Workflow, CircleHelp } from "lucide-react";
import { signedOut, signInHref, type Permission } from "../api";
import { useUnderTabs } from "../lib/underTabs";
import {
  accountStatus,
  capabilityLabel,
  formatTime,
  initials,
  isService,
  personName,
  relativeTime,
  runStatus,
  workflowState,
  type Catalog,
  type Sentence,
  EVERYONE,
  MANAGE_ACCESS,
} from "../lib/format";
import { href } from "../hooks/useRoute";

const { Text, Title, Paragraph } = Typography;

export function InfoHelp({ text }: { text: string }) {
  return <Tooltip title={text} trigger={["hover", "click"]}><Button
    type="text" size="small" shape="circle" aria-label={text} icon={<CircleHelp size={15} />} /></Tooltip>;
}

export function PageHeader({
  eyebrow,
  title,
  description,
  extra,
}: {
  eyebrow?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  extra?: ReactNode;
}) {
  if (useUnderTabs()) return extra ? <div className="page-header page-header-bare"><div className="page-header-extra">{extra}</div></div> : null;
  return (
    <div className="page-header">
      <div>
        {eyebrow && <div className="eyebrow">{eyebrow}</div>}
        <Title level={1} style={{ margin: 0, fontSize: 28 }}>
          {title}
        </Title>
        {description && (
          <Paragraph type="secondary" style={{ margin: "6px 0 0" }}>
            {description}
          </Paragraph>
        )}
      </div>
      {extra && <div className="page-header-extra">{extra}</div>}
    </div>
  );
}

/** Loading skeleton or a recoverable error, for any `useData` record. */
export function LoadState({
  error,
  retry,
  rows = 4,
}: {
  error?: string;
  retry: () => void;
  rows?: number;
}) {
  if (error)
    return (
      <Alert
        type="error"
        showIcon
        title="Couldn’t load this view"
        description={error}
        action={
          signedOut ? (
            <Button size="small" type="primary" href={signInHref()}>
              Sign in
            </Button>
          ) : (
            <Button size="small" onClick={retry}>
              Try again
            </Button>
          )
        }
      />
    );
  return (
    <div role="status" aria-label="Loading">
      <Skeleton active paragraph={{ rows }} />
    </div>
  );
}

export function RecoveryScreen({
  title,
  subtitle,
  to = "/agents",
  label = "Back to agents",
}: {
  title: string;
  subtitle: string;
  to?: string;
  label?: string;
}) {
  return (
    <Result
      status="404"
      title={title}
      subTitle={subtitle}
      extra={
        <Button type="primary" href={href(to)}>
          {label}
        </Button>
      }
    />
  );
}

/** A status as a dot and a word, the same on every page: colour is never the
 *  only cue. Takes the presentation colours from lib/format. */
export function StatusDot({ color, label, hint }: { color: string; label: string; hint?: string }) {
  const tone = color === "green" || color === "success" ? "is-ok"
    : color === "red" || color === "error" ? "is-bad"
    : color === "gold" || color === "orange" || color === "warning" ? "is-warn"
    : color === "blue" || color === "processing" || color === "purple" ? "is-info"
    : "is-muted";
  return (
    <Tooltip title={hint || undefined}>
      <span className={`hz-status ${tone}`}>
        <i aria-hidden />
        {label}
      </span>
    </Tooltip>
  );
}

export function AccountTag({ status }: { status: string }) {
  const s = accountStatus(status);
  return <StatusDot color={s.color} label={s.label} hint={s.hint} />;
}

export function WorkflowStateTag({ state }: { state: string }) {
  const s = workflowState(state);
  return <StatusDot color={s.color} label={s.label} hint={s.hint} />;
}

export function RunStatusTag({ status }: { status: string }) {
  const s = runStatus(status);
  return <StatusDot color={s.color} label={s.label} hint={s.hint} />;
}

export function CapabilityTag({
  permission,
  catalog,
  via,
}: {
  permission: string;
  catalog?: Catalog | null;
  /** How the capability is held when it is not a direct grant. */
  via?: "inherited" | "public";
}) {
  const meta: Permission | undefined = catalog?.[permission];
  // Inherited Agent manager comes only from being an organization
  // administrator, so it is named for that role, not as an agent manager.
  const label = via === "inherited" && permission === MANAGE_ACCESS ? "Administrator" : capabilityLabel(permission, catalog);
  const hint = [
    meta?.description,
    meta?.sensitive ? "Sensitive capability." : "",
    meta?.obsolete ? "No longer available in this agent; remove it under Edit access." : "",
    !meta?.obsolete && meta?.available === false ? `${meta.status || "Not configured"}: it can’t run until configured.` : "",
    via === "inherited"
      ? "Held through organization administrator rights; change it under People."
      : via === "public"
        ? "Held because this agent is open to everyone signed in."
        : "",
  ]
    .filter(Boolean)
    .join(" ");
  return (
    <Tooltip title={hint || undefined}>
      <Tag
        color={meta?.sensitive ? "orange" : via ? "default" : "blue"}
        variant={via ? "outlined" : "filled"}
        style={{ marginInlineEnd: 0 }}
      >
        {label}
        {via === "inherited" ? " · inherited" : via === "public" ? " · everyone" : ""}
        {meta?.obsolete ? " · no longer available" : ""}
      </Tag>
    </Tooltip>
  );
}

export function PersonAvatar({
  subject,
  display,
  size,
}: {
  subject: string;
  display?: string | null;
  size?: number;
}) {
  if (isService(subject))
    return <Avatar size={size} shape="square" className="hz-avatar service" icon={<Workflow size={16} />} />;
  return (
    <Avatar size={size} className={`hz-avatar${subject === EVERYONE ? " everyone" : ""}`}>
      {initials(subject, display)}
    </Avatar>
  );
}

/** Name on top, identity underneath — the identity is what grants attach to. */
export function PersonCell({
  subject,
  display,
  link,
  onOpen,
  openLabel,
}: {
  subject: string;
  display?: string | null;
  link?: string;
  /** Opens something in place (a drawer) instead of following `link`. */
  onOpen?: () => void;
  /** Its accessible name, which keeps the visible name in it. */
  openLabel?: string;
}) {
  const name = personName(subject, display);
  return (
    <Space align="center">
      <PersonAvatar subject={subject} display={display} />
      <div className="person-cell">
        {onOpen ? <button type="button" className="row-name hz-row-name" onClick={onOpen} aria-label={openLabel}>{name}</button>
          : link ? <a className="hz-row-name" href={link}>{name}</a> : <Text strong className="hz-row-name">{name}</Text>}
        {name !== subject && (
          <div>
            <Text type="secondary" className="identity">
              {subject}
            </Text>
          </div>
        )}
      </div>
    </Space>
  );
}

export function AgentAvatar({ size = 36 }: { size?: number }) {
  return (
    <Avatar
      size={size}
      shape="square"
      className="hz-avatar agent"
      icon={<Sparkle size={Math.round(size * 0.5)} aria-hidden />}
    />
  );
}

/** A person's role (organization or chat-app administrator). Neutral, so it
 * never reads as an account status; theme tokens keep it legible in both themes. */
export function RoleBadge({ children }: { children: ReactNode }) {
  return (
    <Tag className="hz-role-badge" icon={<ShieldCheck size={12} aria-hidden />}>
      {children}
    </Tag>
  );
}

export type Role = "admin" | "user" | "reader" | "service";

/** A person's role as one badge wherever roles show (People, a person's
 *  details): Administrator stands out, User is neutral (founder review). */
export function RoleTag({ role }: { role: Role }) {
  const label = { admin: "Administrator", user: "User", reader: "Reader", service: "Service" }[role];
  const Icon = role === "admin" ? ShieldCheck : role === "service" ? Workflow : UserRound;
  return (
    <Tag className={`hz-role-badge is-${role}${role === "admin" ? " hz-tag-accent" : ""}`} icon={<Icon size={12} aria-hidden />}>
      {label}
    </Tag>
  );
}

export function When({ value }: { value: number | string | null | undefined }) {
  return (
    <Tooltip title={formatTime(value)}>
      <span className="when">{relativeTime(value)}</span>
    </Tooltip>
  );
}

export function SentenceText({ sentence }: { sentence: Sentence }) {
  return (
    <div className="sentence">
      <div>
        {sentence.parts.map((part, i) =>
          part.kind ? (
            // The first named part (who acted) is the row's name in Activity.
            <Text key={i} strong={part.kind !== "capability"} code={part.kind === "tool"}
              className={i === sentence.parts.findIndex((p) => p.kind && p.kind !== "capability" && p.kind !== "tool") ? "hz-row-name" : undefined}>
              {part.text}
            </Text>
          ) : (
            <span key={i}>{part.text}</span>
          ),
        )}
      </div>
      {sentence.detail && (
        <Text type="secondary" className="sentence-detail">
          {sentence.detail}
        </Text>
      )}
    </div>
  );
}

/** Every table pages at 20 rows, and shows page controls only when there is
 *  more than one page (founder review, HUB-140). */
export const PAGED = { pageSize: 20, hideOnSinglePage: true, showSizeChanger: false } as const;
