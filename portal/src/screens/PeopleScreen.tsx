import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  App,
  Button,
  Descriptions,
  Drawer,
  Dropdown,
  Empty,
  Input,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { ChevronRight, MoreHorizontal, RefreshCw, Search, UserPlus } from "lucide-react";
import {
  ApiError,
  request,
  query,
  type BlockResult,
  type Hub,
  type Me,
  type Person,
  type SignInLink,
  usesSignInLinks,
} from "../api";
import { errorText, useData } from "../hooks/useData";
import { useCatalogs } from "../hooks/useCatalogs";
import { href, hrefWith, navigate, personHref, useHashQuery } from "../hooks/useRoute";
import {
  AccountTag,
  CapabilityTag,
  LoadState,
  PersonAvatar,
  PersonCell,
  RoleTag,
  StatusDot,
  When,
  type Role,
} from "../components/common";
import {
  isService,
  personName,
  relativeTime,
} from "../lib/format";
import { orderCapabilities } from "./access/plan";
import { AccountDrawer, OneTimeLink, OneTimePassword, PasswordField } from "./people/AccountDrawer";
import { passwordProblem } from "./people/password";

const { Text, Title, Paragraph } = Typography;
const PAGE = 20;   // one page of rows everywhere (founder review, HUB-140)

type PeoplePage = { people: Person[]; total: number };

/** A person's role for the Role badge. */
const roleOf = (p: Person): Role =>
  p.organization_admin ? "admin" : p.reader ? "reader" : isService(p.subject) ? "service" : "user";

export function PeopleScreen({
  me,
  hubs,
  selected,
  embedded = false,
}: {
  me: Me;
  hubs: Hub[];
  selected?: string;
  embedded?: boolean;
}) {
  const { message } = App.useApp();
  // Filters live in the URL so refresh, Back and shared links restore the view.
  const [q, setQuery] = useHashQuery();
  const search = q.q || "";
  const status = q.status || "";
  const role = q.role || "";
  const agent = q.agent || "";
  const page = Math.max(1, Number(q.page) || 1);
  const filtersActive = !!(search || status || role || agent);
  const searchTimer = useRef<ReturnType<typeof setTimeout>>(undefined);
  // Keyed by a reset token (not the changing value) so a debounced commit doesn't
  // remount the input and steal focus; Reset bumps it to clear the field.
  const [resetToken, setResetToken] = useState(0);
  // Cancel a pending search debounce on unmount so it cannot rewrite the next
  // screen's URL query after navigation.
  useEffect(() => () => clearTimeout(searchTimer.current), []);
  const data = useData<PeoplePage>(
    "/people" +
      query({ q: search, status, role, agent, offset: (page - 1) * PAGE, limit: PAGE }),
  );
  const [refreshing, setRefreshing] = useState(false);
  const [adding, setAdding] = useState(false);
  const agentName = (key: string) => hubs.find((h) => h.key === key)?.name ?? key;
  // Sign-in facts come only for organization administrators.
  const signInFacts = embedded && (data.data?.people ?? []).some((p) => "two_step" in p);
  const resetFilters = () => {
    setResetToken((t) => t + 1); // remount the search input so its defaultValue clears
    setQuery({ q: undefined, status: undefined, role: undefined, agent: undefined, page: undefined });
  };

  async function refreshAccounts() {
    setRefreshing(true);
    try {
      const r = await request<{ count: number }>("/people/refresh", {});
      message.success(`Checked ${r.count} chat ${r.count === 1 ? "account" : "accounts"}.`);
      data.reload();
    } catch (e) {
      message.error(errorText(e));
    } finally {
      setRefreshing(false);
    }
  }

  return (
    <>
      <div className="panel">
        <div className="panel-heading">
          <div>
            <Title level={1} style={{ fontSize: 28 }}>People</Title>
            <Paragraph type="secondary">
              {me.can_create_accounts
                ? "Manage people and their agent access."
                : "Manage access to your agents."}
            </Paragraph>
          </div>
          {(me.org_admin || me.can_create_accounts) && (
            <Space wrap>
              {me.org_admin && (
                <Tooltip title="Re-reads the chat app’s account directory to update account states. Does not create accounts.">
                  <Button icon={<RefreshCw size={16} />} loading={refreshing} onClick={() => void refreshAccounts()}>
                    Refresh accounts
                  </Button>
                </Tooltip>
              )}
              {me.can_create_accounts && (
                <Button type="primary" icon={<UserPlus size={16} />} onClick={() => setAdding(true)}>
                  Add user
                </Button>
              )}
            </Space>
          )}
        </div>


        <div className="toolbar">
          <Input
            key={`search:${resetToken}`}
            aria-label="Search people"
            prefix={<Search size={16} />}
            placeholder="Search by name or email"
            defaultValue={search}
            onChange={(e) => {
              const v = e.target.value;
              clearTimeout(searchTimer.current);
              searchTimer.current = setTimeout(
                () => setQuery({ q: v.trim() || undefined, page: undefined }),
                250,
              );
            }}
            allowClear
            style={{ maxWidth: 260 }}
          />
          <Select
            aria-label="Account status"
            value={status || undefined}
            onChange={(v) => setQuery({ status: v, page: undefined })}
            placeholder="Any status"
            allowClear
            style={{ minWidth: 170 }}
            options={[
              { value: "active", label: "Active" },
              { value: "awaiting-signup", label: "Not signed up yet" },
              { value: "pending-approval", label: "Awaiting approval" },
              { value: "blocked", label: "Blocked" },
              { value: "disabled", label: "Turned off by directory" },
              { value: "service", label: "Legacy service identity" },
            ]}
          />
          <Select
            aria-label="Role"
            value={role || undefined}
            onChange={(v) => setQuery({ role: v, page: undefined })}
            placeholder="Any role"
            allowClear
            style={{ minWidth: 150 }}
            options={[
              { value: "admin", label: "Administrator" },
              { value: "regular", label: "User" },
              { value: "service", label: "Legacy service identity" },
            ]}
          />
          <Select
            aria-label="Agent"
            value={agent || undefined}
            onChange={(v) => setQuery({ agent: v, page: undefined })}
            placeholder="Any agent"
            allowClear
            style={{ minWidth: 170 }}
            options={hubs.map((h) => ({ value: h.key, label: h.name }))}
          />
          {filtersActive && (
            <Button type="link" onClick={resetFilters}>
              Reset filters
            </Button>
          )}
          <span style={{ marginLeft: "auto" }} />
          {data.data && (
            <Text type="secondary">
              {data.data.total} {data.data.total === 1 ? "person" : "people"}
              {data.at ? ` · updated ${relativeTime(data.at)}` : ""}
            </Text>
          )}
        </div>

        {!data.data ? (
          <LoadState error={data.error} retry={data.reload} />
        ) : (
          <Table<Person>
            className="people-table"
            rowKey="subject"
            size="middle"
            dataSource={data.data.people}
            scroll={{ x: embedded ? 620 : 720 }}
            rowClassName="clickable"
            onRow={(p) => ({ onClick: (e) => { if (!(e.target as HTMLElement).closest("a, button")) location.hash = personHref(p.subject).slice(1); } })}
            pagination={{
              current: page,
              pageSize: PAGE,
              total: data.data.total,
              onChange: (p) => setQuery({ page: p > 1 ? String(p) : undefined }),
              showSizeChanger: false,
              hideOnSinglePage: true,
            }}
            locale={{
              emptyText: (
                <Empty
                  description={
                    filtersActive
                      ? "No one matches these filters."
                      : "No one has access yet. Grant access from an agent’s Access tab; people appear here once they hold any access."
                  }
                >
                  {filtersActive && <Button onClick={resetFilters}>Reset filters</Button>}
                </Empty>
              ),
            }}
            columns={[
              {
                title: "Person", className: "col-person",
                key: "person",
                width: embedded ? 280 : undefined,
                render: (_, p) => (
                  <PersonCell subject={p.subject} display={p.display} link={personHref(p.subject)} />
                ),
              },
              {
                title: "Role",
                key: "role",
                width: 150,
                render: (_, p) => <RoleTag role={roleOf(p)} />,
              },
              {
                title: "Status",
                key: "status",
                width: embedded ? 150 : 140,
                render: (_, p) => <AccountTag status={p.status} />,
              },
              {
                title: "Agents", className: "col-agents",
                key: "agents",
                render: (_, p) => {
                  const entries = Object.entries(p.access).filter(([, perms]) => perms.length);
                  if (!entries.length) return <Text type="secondary">No agent access</Text>;
                  if (embedded) {
                    // The first agents by name, then a count, so a row stays one line.
                    const names = entries.map(([h]) => agentName(h));
                    return (
                      <Tooltip title={names.join(", ")}>
                        <span className="people-agents">
                          {names.slice(0, 2).join(", ")}
                          {names.length > 2 && <Text type="secondary"> and {names.length - 2} more</Text>}
                        </span>
                      </Tooltip>
                    );
                  }
                  return (
                    <Space wrap size={[6, 6]}>
                      {entries.map(([h, perms]) => (
                        <Tooltip key={h} title={`${perms.length} ${perms.length === 1 ? "capability" : "capabilities"} — open for details`}>
                          <Tag>
                            {agentName(h)} · {perms.length} {perms.length === 1 ? "capability" : "capabilities"}
                          </Tag>
                        </Tooltip>
                      ))}
                    </Space>
                  );
                },
              },
              ...(signInFacts ? [
                {
                  title: "Two-step", className: "col-twostep",
                  key: "two_step",
                  width: 120,
                  render: (_: unknown, p: Person) => p.two_step == null ? <Text type="secondary">—</Text>
                    : p.two_step ? <StatusDot color="green" label="On" /> : <StatusDot color="gold" label="Off" />,
                },
                {
                  title: "Last sign-in", className: "col-last",
                  key: "last_sign_in",
                  width: 140,
                  render: (_: unknown, p: Person) => p.last_sign_in
                    ? <When value={new Date(p.last_sign_in * 1000).toISOString()} />
                    : <Text type="secondary">{p.two_step == null ? "No account yet" : "Never"}</Text>,
                },
              ] : []),
              {
                title: "", className: "col-open",
                key: "open",
                width: 40,
                align: "right",
                render: (_, p) => <ChevronRight size={16} aria-label={`Open ${personName(p.subject, p.display)}`} className="row-chevron" />,
              },
            ]}
          />
        )}
      </div>
      <PersonDrawer
        subject={selected}
        me={me}
        hubs={hubs}
        onChanged={data.reload}
      />
      {me.can_create_accounts && (
        <AccountDrawer
          open={adding}
          me={me}
          hubs={hubs}
          onClose={() => setAdding(false)}
          onCreated={data.reload}
        />
      )}
    </>
  );
}

type AccountInfo = {
  subject: string;
  name: string | null;
  role: string | null;
  sign_in?: "password" | "google" | "directory" | null;
  /** "admin" | "user" when both halves agree; "console_only" | "chat_only" when not. */
  administrator?: string;
};

const SIGN_IN_WORDS = { invited: "Nothing yet. They haven’t used their sign-in link", password: "A password", google: "Google or single sign-on", directory: "Your company directory" };

const MISMATCH: Record<string, string> = {
  console_only: "Their administrator role is only partly set. Choose a role to fix it.",
  chat_only: "Their administrator role is only partly set. Choose a role to fix it.",
};

/**
 * A user's details: who they are, their role, their access by agent, and (for
 * administrators) a password reset, and Reactivate and Delete in the "…" menu. Every action is
 * re-checked by the server and recorded in Activity.
 */
function PersonDrawer({
  subject,
  me,
  hubs,
  onChanged,
}: {
  subject?: string;
  me: Me;
  hubs: Hub[];
  onChanged: () => void;
}) {
  const { modal, message } = App.useApp();
  const open = !!subject;
  const data = useData<PeoplePage>(
    subject ? "/people" + query({ q: subject, limit: 200 }) : null,
  );
  const person = data.data?.people.find((p) => p.subject === subject);
  const catalogs = useCatalogs(hubs.map((h) => h.key));
  const manageAccount =
    !!me.account_admin && !!person?.owui_id && !isService(person.subject) && person.subject !== me.subject;
  // Block stops someone at once (offboarding, a lost device): every session,
  // API key and assistant connection ends, and their access is removed.
  const canReactivate = me.org_admin && !!person?.suspended;
  const canBlock = me.org_admin && !!person && !person.suspended && !isService(person.subject)
    && person.subject !== me.subject;
  const info = useData<AccountInfo>(
    manageAccount && person ? `/accounts/${encodeURIComponent(person.subject)}` : null,
  );
  const [panel, setPanel] = useState<"" | "password" | "delete">("");
  // The account that has no way to sign in (its last one was unlinked), or "".
  const [noWayIn, setNoWayIn] = useState("");
  const [password, setPassword] = useState("");
  const [shown, setShown] = useState("");
  // Hubzoid accounts: a reset gives a one-time link instead of a password.
  const links = usesSignInLinks(me);
  const [shownLink, setShownLink] = useState<SignInLink | null>(null);
  const [touched, setTouched] = useState(false);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [roleRetry, setRoleRetry] = useState<"" | "user" | "admin">("");
  const name = person ? personName(person.subject, person.display) : (subject ?? "");
  const access = useMemo(
    () => (person ? Object.entries(person.access).filter(([, perms]) => perms.length) : []),
    [person],
  );
  const addable = hubs.filter(
    (h) => h.key in (me.grantable ?? {}) && !access.some(([k]) => k === h.key),
  );
  const path = person ? `/accounts/${encodeURIComponent(person.subject)}` : "";
  const role = info.data?.administrator;
  // One person's open panel (a delete half-typed, a password just shown) never
  // carries over to the next person opened, such as after a deletion.
  const [panelsFor, setPanelsFor] = useState(subject);
  if (panelsFor !== subject) {
    setPanelsFor(subject);
    setPanel("");
    setPassword("");
    setShown("");
    setShownLink(null);
    setTyped("");
    setError("");
    setRoleRetry("");
  }

  function close() {
    if (busy) return;
    setPanel("");
    setPassword("");
    setShown("");
    setShownLink(null);
    setTyped("");
    navigate("/people");
  }

  /** The account security actions live on the sign-in API (/api/people/...),
   *  and resetting MFA asks the administrator to confirm it's them first. */
  async function signInAction(action: "reset-mfa" | "revoke-credentials", question: string, done: string) {
    if (!person?.owui_id) return;
    const ok = await new Promise<boolean>((resolve) =>
      modal.confirm({ title: "Are you sure?", content: question, okText: "Yes", onOk: () => resolve(true),
                      onCancel: () => resolve(false) }));
    if (!ok) return;
    setBusy(true);
    setError("");
    const send = () => fetch(`/api/people/${encodeURIComponent(person.owui_id as string)}/${action}`, {
      method: "POST", credentials: "same-origin", headers: { accept: "application/json" } });
    try {
      let r = await send();
      if (r.status === 403) {
        const body = await r.json().catch(() => ({}));
        if (body?.detail?.code === "reauth_required") {
          const proved = await confirmItsYou(body.detail.reauth ?? {});
          if (!proved) return;
          r = await send();
        }
      }
      if (!r.ok) {
        const body = await r.json().catch(() => ({}));
        throw new Error(body?.detail?.message || `The server answered ${r.status}.`);
      }
      message.success(done);
      data.reload();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function confirmItsYou(options: { password?: boolean; code?: boolean }): Promise<boolean> {
    let password = "";
    let code = "";
    return await new Promise<boolean>((resolve) =>
      modal.confirm({
        title: "Confirm it's you",
        okText: "Confirm",
        content: (
          <Space direction="vertical" style={{ width: "100%" }}>
            <Text type="secondary">For your security, confirm before changing someone's sign-in.</Text>
            {options.password !== false && (
              <Input.Password placeholder="Your password" autoFocus onChange={(e) => { password = e.target.value; }} />
            )}
            {options.code && (
              <Input placeholder="Code from your authenticator app" inputMode="numeric" onChange={(e) => { code = e.target.value; }} />
            )}
          </Space>
        ),
        onOk: async () => {
          const r = await fetch("/api/auth/reauth", {
            method: "POST", credentials: "same-origin",
            headers: { "content-type": "application/json", accept: "application/json" },
            body: JSON.stringify({ password, code }),
          });
          if (!r.ok) {
            message.error("That didn't match. Try again.");
            throw new Error("reauth failed");
          }
          resolve(true);
        },
        onCancel: () => resolve(false),
      }));
  }

  async function call(sub: string, body: unknown, done: string, method?: "POST" | "DELETE") {
    setBusy(true);
    setError("");
    try {
      await request(path + sub, body, undefined, method);
      message.success(done);
      info.reload();
      data.reload();
      onChanged();
      return true;
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function setRole(next: "user" | "admin") {
    setBusy(true);
    setError("");
    setRoleRetry("");
    try {
      await request(path + "/role", { role: next });
      message.success(next === "admin" ? `${name} is an Administrator.` : `${name} is a User.`);
    } catch (e) {
      const err = e instanceof ApiError ? e : null;
      setError(err ? err.message : errorText(e));
      // One side is set and the other isn't: the same request finishes it.
      if (err?.code === "role_partial") setRoleRetry(next);
    } finally {
      setBusy(false);
      info.reload();
      data.reload();
      onChanged();
    }
  }

  const confirmRole = (next: "user" | "admin") =>
    modal.confirm({
      title: next === "admin" ? `Make ${name} an Administrator?` : `Make ${name} a User?`,
      content:
        next === "admin"
          ? "They can manage users and access for every agent, and the chat app’s settings."
          : "They keep their access to agents but can no longer manage users, access or the chat app’s settings.",
      okText: next === "admin" ? "Make Administrator" : "Make User",
      okButtonProps: { danger: next === "admin" },
      onOk: () => setRole(next),
    });

  async function reactivate() {
    if (!person) return;
    setBusy(true);
    setError("");
    try {
      const result = await request<BlockResult>("/people/block", { subject: person.subject, suspended: false });
      // The server says when they still can't use agents (their account is unavailable).
      if (result.message) message.warning(result.message);
      else message.success(`${name} is active again.`);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
    } finally {
      setBusy(false);
      info.reload();
      data.reload();
      onChanged();
    }
  }

  async function block() {
    if (!person) return;
    setBusy(true);
    setError("");
    try {
      await request<BlockResult>("/people/block", { subject: person.subject, suspended: true });
      message.success(`${name} is blocked.`);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
    } finally {
      setBusy(false);
      info.reload();
      data.reload();
      onChanged();
    }
  }

  const confirmBlock = () =>
    modal.confirm({
      title: `Block ${name}?`,
      content:
        "They are signed out everywhere, their API keys and assistant connections stop, and all their " +
        "agent access is removed. They can't sign back in until an administrator reactivates them; " +
        "reactivating doesn't give the access back.",
      okText: "Block",
      okButtonProps: { danger: true },
      onOk: () => block(),
    });

  const confirmReactivate = () =>
    modal.confirm({
      title: `Reactivate ${name}?`,
      content:
        "Access removed by the block isn’t restored.",
      okText: "Reactivate",
      onOk: () => reactivate(),
    });

  async function resetPassword() {
    setTouched(true);
    if (passwordProblem(password)) return;
    if (await call("/password", { password }, `New password set for ${name}. Their other sessions were signed out.`)) {
      setShown(password);
      setPassword("");
      setTouched(false);
    }
  }

  /** Hubzoid accounts: the current password stops working, their sessions
   *  end, and a one-time link lets them set a new one. */
  async function resetWithLink() {
    setBusy(true);
    setError("");
    try {
      const result = await request<SignInLink>(path + "/password", {});
      setShownLink(result);
      message.success(`Password reset for ${name}. They were signed out everywhere.`);
      info.reload();
      data.reload();
      onChanged();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
    } finally {
      setBusy(false);
    }
  }

  /** #213: switch an existing account to Google sign-in only, or back to a
   *  password (which gives a one-time link, shown in the password panel). */
  async function switchSignIn(next: "google" | "password") {
    setBusy(true);
    setError("");
    try {
      const result = await request<SignInLink & { needs_link?: boolean }>(path + "/sign-in", { sign_in: next });
      if (next === "password") {
        setShownLink(result);
        setPanel("password");
        message.success(`${name} signs in with a password again. Send them the link to set it.`);
      } else {
        // The switch ended every earlier link: never offer one still on screen.
        setShownLink(null);
        setPanel("");
        if (result.needs_link) {
          message.warning(`${name} now signs in with Google only. They haven’t linked Google yet, so if `
            + "they can’t sign in, choose Switch back to password.");
        } else {
          message.success(`${name} now signs in with Google only. They were signed out everywhere.`);
        }
      }
      info.reload();
      data.reload();
      onChanged();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
    } finally {
      setBusy(false);
    }
  }

  const confirmGoogleOnly = () =>
    modal.confirm({
      title: `Switch ${name} to Google sign-in only?`,
      content: "Their password stops working and they’re signed out everywhere, API keys included. "
        + `From then on they sign in with Google as ${person?.subject ?? "their email"}. `
        + "If they can’t sign in, switch them back to a password.",
      okText: "Switch to Google only",
      onOk: () => switchSignIn("google"),
    });

  const roleControl = () => {
    if (!manageAccount) return person ? <RoleTag role={roleOf(person)} /> : null;
    if (!info.data)
      return info.error ? <Text type="warning">Couldn’t read their role</Text> : <Text type="secondary">Loading…</Text>;
    if (role === "pending")
      return (
        <Space wrap>
          <Tag color="gold">Awaiting approval</Tag>
          <Button size="small" loading={busy} onClick={() => void call("/approve", {}, `${name} is approved.`)}>
            Approve
          </Button>
        </Space>
      );
    const value = role === "admin" ? "admin" : role === "user" ? "user" : undefined;
    return (
      <Space wrap size={[8, 4]}>
        <Select
          aria-label="Role"
          style={{ minWidth: 160 }}
          value={value}
          placeholder="Choose a role"
          disabled={busy}
          options={[
            { value: "user", label: "User" },
            { value: "admin", label: "Administrator" },
          ]}
          onChange={(v) => confirmRole(v as "user" | "admin")}
        />
        {role && MISMATCH[role] && (
          <Tooltip title={MISMATCH[role]}>
            <Tag color="orange">Needs attention</Tag>
          </Tooltip>
        )}
      </Space>
    );
  };

  // Their sign-in, when Hubzoid doesn't hold a password for them.
  const passwordHelp =
    info.data?.sign_in === "directory" ? "Signs in through your company directory, which manages their password."
    : info.data?.sign_in === "google" && !!noWayIn && noWayIn === person?.owui_id
      ? `${name} has no way to sign in. Switch back to password to get a one-time link to send them.`
    : info.data?.sign_in === "google" ? "Signs in with Google, which manages their password."
    : "People here sign in with Google, so there is no password to reset.";
  const googleOrganization = me.sign_in?.method === "google";
  const passwordReset = !googleOrganization && info.data?.sign_in !== "directory" && info.data?.sign_in !== "google";
  // Offered where a new account could be Google-only: Google attaches by email here.
  const toGoogle = !googleOrganization && info.data?.sign_in === "password" && !!me.sign_in?.google;
  const toPassword = info.data?.sign_in === "google" && !!me.sign_in?.password;

  return (
    <Drawer
      open={open}
      onClose={close}
      size={520}
      closable={!busy}
      mask={{ closable: !busy }}
      keyboard={!busy}
      destroyOnHidden
      title={
        person ? (
          <div className="hz-person-title">
            <PersonAvatar subject={person.subject} display={person.display} size={40} />
            <div className="hz-person-who">
              <div className="hz-person-name">{name}</div>
              {name !== person.subject && <div className="hz-person-email identity">{person.subject}</div>}
            </div>
          </div>
        ) : (
          "User"
        )
      }
      extra={
        (manageAccount || canReactivate || canBlock) && (
          <Dropdown
            trigger={["click"]}
            menu={{
              items: [
                ...(canReactivate ? [{ key: "reactivate", label: "Reactivate", disabled: busy }] : []),
                ...(canBlock ? [{ key: "block", danger: true, label: "Block", disabled: busy }] : []),
                ...(manageAccount ? [{ key: "delete", danger: true, label: "Delete user" }] : []),
              ],
              onClick: ({ key }) =>
                key === "reactivate" ? confirmReactivate() : key === "block" ? confirmBlock() : setPanel("delete"),
            }}
          >
            <Button type="text" aria-label="More actions" icon={<MoreHorizontal size={18} />} />
          </Dropdown>
        )
      }
    >
      {!data.data ? (
        <LoadState error={data.error} retry={data.reload} />
      ) : !person ? (
        <Empty description="No user with this email has access to an agent you manage.">
          <Button href={href("/people")}>Back to people</Button>
        </Empty>
      ) : (
        <div className="drawer-body hz-person">
          {error && (
            <Alert
              type="error"
              showIcon
              title={error}
              action={
                roleRetry && (
                  <Button size="small" loading={busy} onClick={() => void setRole(roleRetry)}>
                    Try again
                  </Button>
                )
              }
            />
          )}
          {person.status === "pending-approval" && !person.suspended ? (
            // A sign-up awaiting approval also carries account_unavailable (#208).
            <Alert type="info" showIcon title="Awaiting approval"
                   description="They signed up and can’t use the chat app until their account is approved." />
          ) : person.account_unavailable && !person.suspended ? (
            <Alert type="warning" showIcon title="Their account is unavailable (removed or not found)." />
          ) : null}

          {panel === "delete" && (
            <div className="agent-access hz-danger-zone">
              <Text strong>Delete {name}?</Text>
              <Paragraph style={{ margin: 0 }}>
                They can no longer sign in, their API keys end and all their access is removed. Their chats,
                activity history, usage records and published artifacts are kept under their name; their share links
                stop working. Their email can be used for a new account. This can’t be undone.
              </Paragraph>
              <div className="field">
                <label className="field-label" htmlFor="delete-confirm">
                  Type {person.subject} to confirm
                </label>
                <Input
                  id="delete-confirm"
                  autoComplete="off"
                  inputMode="email"
                  value={typed}
                  onChange={(e) => setTyped(e.target.value)}
                />
              </div>
              <Space wrap>
                <Button
                  danger
                  type="primary"
                  loading={busy}
                  disabled={typed.trim().toLowerCase() !== person.subject}
                  onClick={() =>
                    void call("", { confirm_email: typed.trim() }, `${name} was deleted.`, "DELETE").then((ok) => {
                      if (ok) navigate("/people");
                    })
                  }
                >
                  Delete user
                </Button>
                <Button disabled={busy} onClick={() => { setPanel(""); setTyped(""); }}>
                  Cancel
                </Button>
              </Space>
            </div>
          )}

          <section>
            <Title level={5} className="hz-facts-head">Account</Title>
            <Descriptions
              size="small"
              column={1}
              colon={false}
              className="hz-facts"
              items={[
                { key: "role", label: "Role", children: roleControl() },
                { key: "status", label: "Status", children: <AccountTag status={person.status} /> },
                // Administrators have the Sign-in section below, with its actions.
                ...(!manageAccount && person.sign_in
                  ? [{ key: "sign_in", label: "Signs in with", children: SIGN_IN_WORDS[person.sign_in] }]
                  : []),
                ...(person.two_step != null
                  ? [{ key: "two_step", label: "Two-step", children: person.two_step
                      ? <StatusDot color="green" label="On" /> : <StatusDot color="gold" label="Off" /> }]
                  : []),
                ...(person.last_sign_in !== undefined
                  ? [{ key: "last_sign_in", label: "Last sign-in", children: person.last_sign_in
                      ? <When value={new Date(person.last_sign_in * 1000).toISOString()} />
                      : <Text type="secondary">Never</Text> }]
                  : []),
                ...(person.can_edit_name && !isService(person.subject)
                  ? [
                      {
                        key: "name",
                        label: "Name",
                        children: (
                          <NameEditor
                            subject={person.subject}
                            name={person.display ?? ""}
                            onSaved={() => {
                              data.reload();
                              onChanged();
                            }}
                          />
                        ),
                      },
                    ]
                  : []),
                ...((me.org_admin || person.can_edit_details) && !isService(person.subject)
                  ? [
                      {
                        key: "phone",
                        label: "Phone",
                        children: (
                          <PhoneEditor
                            subject={person.subject}
                            phone={person.phone ?? null}
                            setBy={person.phone_set_by ?? null}
                            canConfirm={!!me.org_admin}
                            onSaved={() => {
                              data.reload();
                              onChanged();
                            }}
                          />
                        ),
                      },
                    ]
                  : !isService(person.subject)
                    ? [
                        {
                          key: "details",
                          label: "Name and phone",
                          children: (
                            <Text type="secondary">
                              {person.subject === me.subject
                                ? "Change your name in Account > Profile. An organization administrator manages your phone."
                                : "Their access goes beyond what you can give, so an organization administrator manages their name and phone."}
                            </Text>
                          ),
                        },
                      ]
                  : []),
              ]}
            />
          </section>

          {manageAccount && (
            <section>
              <Title level={5} className="hz-facts-head">Sign-in</Title>
              {!passwordReset && <Paragraph type="secondary" style={{ margin: "0 0 8px" }}>{passwordHelp}</Paragraph>}
              {/* Buttons only: each one says what it does when clicked (founder review). */}
              <Space wrap>
                {passwordReset && (
                  <Button
                    disabled={busy}
                    onClick={() => {
                      setPanel(panel === "password" ? "" : "password");
                      setShown("");
                      setShownLink(null);
                    }}
                  >
                    Reset password
                  </Button>
                )}
                {toGoogle && (
                  <Button disabled={busy} onClick={confirmGoogleOnly}>
                    Switch to Google sign-in only
                  </Button>
                )}
                {toPassword && (
                  <Button disabled={busy} onClick={() => void switchSignIn("password")}>
                    Switch back to password
                  </Button>
                )}
                {person.two_step !== false && (
                  <Button disabled={busy || !person?.owui_id}
                    onClick={() => void signInAction("reset-mfa",
                      "Reset their two-step sign-in? They set it up again at their next sign-in, and are signed out everywhere now.",
                      "Two-step sign-in reset. They're signed out everywhere.")}>
                    Reset two-step sign-in
                  </Button>
                )}
                <Button disabled={busy || !person?.owui_id}
                  onClick={() => void signInAction("revoke-credentials",
                    "Sign them out on every device and end their API keys and assistant connections?",
                    "Signed out everywhere.")}>
                  Sign out everywhere
                </Button>
              </Space>
              {person.owui_id && (
                <LinkedSignIns
                  accountId={person.owui_id}
                  name={name}
                  email={person.subject}
                  confirmItsYou={confirmItsYou}
                  onInfo={(id, signIns) => setNoWayIn(signIns?.no_way_in ? id : "")}
                  onChanged={() => {
                    info.reload();
                    data.reload();
                    onChanged();
                  }}
                />
              )}
              {panel === "password" && links && (
                <div className="hz-person-panel">
                  {shownLink ? (
                    shownLink.link ? (
                      <OneTimeLink link={shownLink.link} expiresAt={shownLink.expires_at} />
                    ) : (
                      <Alert type="warning" showIcon title="The sign-in link couldn’t be made. Try again." />
                    )
                  ) : (
                    <>
                      <Text type="secondary">Their password stops working and they’re signed out. You get a link to send them.</Text>
                      <Space wrap>
                        <Button type="primary" loading={busy} onClick={() => void resetWithLink()}>
                          Reset and create sign-in link
                        </Button>
                        <Button disabled={busy} onClick={() => setPanel("")}>
                          Cancel
                        </Button>
                      </Space>
                    </>
                  )}
                </div>
              )}
              {panel === "password" && !links && (
                <div className="hz-person-panel">
                  {shown ? (
                    <OneTimePassword password={shown} />
                  ) : (
                    <>
                      <PasswordField id="reset-password" value={password} onChange={setPassword} touched={touched} />
                      <Space wrap>
                        <Button type="primary" loading={busy} onClick={() => void resetPassword()}>
                          Set password
                        </Button>
                        <Button disabled={busy} onClick={() => { setPanel(""); setPassword(""); }}>
                          Cancel
                        </Button>
                      </Space>
                    </>
                  )}
                </div>
              )}
            </section>
          )}

          <section>
            <Title level={5} className="hz-facts-head">Access by agent</Title>
            {access.length === 0 && <Text type="secondary">No access to any agent you manage.</Text>}
            <div className="access-by-agent">
              {access.map(([h, perms]) => (
                <div key={h} className="agent-access">
                  <div className="agent-access-heading">
                    <Text strong>{hubs.find((x) => x.key === h)?.name ?? h}</Text>
                    <a href={hrefWith(`/agents/${encodeURIComponent(h)}/access`, { edit: person.subject })}>
                      Edit access
                    </a>
                  </div>
                  <Space wrap size={[6, 6]}>
                    {orderCapabilities(perms, Object.keys(catalogs[h] ?? {})).map((p) => (
                      <CapabilityTag key={p} permission={p} catalog={catalogs[h]} />
                    ))}
                  </Space>
                </div>
              ))}
            </div>
            {!person.blocked && addable.length > 0 && (
              <Select
                aria-label="Add an agent"
                placeholder="Add an agent"
                style={{ width: "100%", marginTop: 12 }}
                value={null}
                options={addable.map((h) => ({ value: h.key, label: h.name }))}
                onChange={(k) => {
                  location.hash = hrefWith(`/agents/${encodeURIComponent(String(k))}/access`, {
                    edit: person.subject,
                  }).replace(/^#/, "");
                }}
              />
            )}
            {person.suspended && (
              <Paragraph type="secondary" style={{ margin: "8px 0 0" }}>
                {canReactivate
                  ? "Blocked. Reactivate to give access."
                  : "Blocked. An Administrator can reactivate them."}
              </Paragraph>
            )}
          </section>
        </div>
      )}
    </Drawer>
  );
}


/** The number a person's WhatsApp and Telegram messages come from: a sender
 *  with this number is them. Organization administrators, and agent managers
 *  for people only in agents they manage. A number a manager set (`setBy`)
 *  works only in that manager's agents until an administrator confirms it. */
function PhoneEditor({ subject, phone, setBy, canConfirm, onSaved }: {
  subject: string;
  phone: string | null;
  setBy: string | null;
  canConfirm: boolean;
  onSaved: () => void;
}) {
  const { message } = App.useApp();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function save() {
    setBusy(true);
    setError("");
    try {
      const result = await request<{ phone: string | null }>(
        `/accounts/${encodeURIComponent(subject)}/phone`, { phone: value });
      message.success(result.phone ? "Phone number saved." : "Phone number removed.");
      setEditing(false);
      onSaved();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
    } finally {
      setBusy(false);
    }
  }

  async function confirm() {
    setBusy(true);
    setError("");
    try {
      await request(`/accounts/${encodeURIComponent(subject)}/phone/confirm`, { phone });
      message.success("Phone number confirmed. It now works in every agent they can use.");
      onSaved();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
      // Someone changed the number meanwhile: show the current one.
      if (e instanceof ApiError && e.code === "phone_changed") onSaved();
    } finally {
      setBusy(false);
    }
  }

  if (!editing)
    return (
      <Space direction="vertical" size={4}>
        <Space wrap>
          {phone ? <span className="identity">+{phone}</span> : <Text type="secondary">None</Text>}
          <Button
            size="small"
            disabled={busy}
            onClick={() => {
              setValue(phone ? "+" + phone : "");
              setError("");
              setEditing(true);
            }}
          >
            {phone ? "Change" : "Add"}
          </Button>
          {phone && setBy && canConfirm && (
            <Button size="small" type="primary" loading={busy} onClick={() => void confirm()}>
              Confirm
            </Button>
          )}
        </Space>
        {phone && setBy && (
          <Text type="secondary">
            Set by <span className="identity">{setBy}</span>. It works only in agents they manage until an
            organization administrator confirms it.
          </Text>
        )}
        {error && <Text type="danger" role="alert">{error}</Text>}
      </Space>
    );
  return (
    <Space direction="vertical" size={4} style={{ width: "100%" }}>
      <Space wrap>
        <Input
          aria-label="Phone number"
          aria-describedby="phone-help"
          placeholder="+91 98000 00001"
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onPressEnter={() => void save()}
          style={{ maxWidth: 220 }}
        />
        <Button type="primary" size="small" loading={busy} onClick={() => void save()}>
          Save
        </Button>
        <Button size="small" disabled={busy} onClick={() => setEditing(false)}>
          Cancel
        </Button>
      </Space>
      <Text type="secondary" id="phone-help">
        With the country code. WhatsApp and Telegram messages from this number are theirs. Leave it
        empty to remove it.{!canConfirm && " It works in agents you manage until an organization administrator confirms it."}
      </Text>
      {error && <Text type="danger" role="alert">{error}</Text>}
    </Space>
  );
}

/** A person's name, for organization administrators and for agent managers of
 *  people only in agents they manage. */
function NameEditor({ subject, name, onSaved }: {
  subject: string;
  name: string;
  onSaved: () => void;
}) {
  const { message } = App.useApp();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function save() {
    if (!value.trim()) {
      setError("Enter their name.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await request(`/accounts/${encodeURIComponent(subject)}/name`, { name: value.trim() });
      message.success("Name saved.");
      setEditing(false);
      onSaved();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : errorText(e));
    } finally {
      setBusy(false);
    }
  }

  if (!editing)
    return (
      <Space wrap>
        {name ? <span>{name}</span> : <Text type="secondary">None</Text>}
        <Button
          size="small"
          onClick={() => {
            setValue(name);
            setError("");
            setEditing(true);
          }}
        >
          Change
        </Button>
      </Space>
    );
  return (
    <Space direction="vertical" size={4} style={{ width: "100%" }}>
      <Space wrap>
        <Input
          aria-label="Name"
          maxLength={200}
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onPressEnter={() => void save()}
          style={{ maxWidth: 260 }}
        />
        <Button type="primary" size="small" loading={busy} onClick={() => void save()}>
          Save
        </Button>
        <Button size="small" disabled={busy} onClick={() => setEditing(false)}>
          Cancel
        </Button>
      </Space>
      {error && <Text type="danger" role="alert">{error}</Text>}
    </Space>
  );
}

type SignIns = {
  linked: { provider: string; email: string; matches: boolean; usable?: boolean }[];
  password: boolean;
  google_org: boolean;
  /** Nothing signs them in until an administrator switches them back to a password. */
  no_way_in?: boolean;
};
const PROVIDER_NAMES: Record<string, string> = { google: "Google", microsoft: "Microsoft" };

/** The sign-ins linked to someone's account (administrators), flagging one
 *  whose email isn't theirs: whoever owns it signs in as them. Unlink ends the
 *  sessions it started; when it is their only way in, the question says what
 *  happens next before anything changes. */
function LinkedSignIns({ accountId, name, email, confirmItsYou, onChanged, onInfo }: {
  accountId: string;
  name: string;
  email: string;
  confirmItsYou: (options: { password?: boolean; code?: boolean }) => Promise<boolean>;
  onChanged: () => void;
  onInfo: (accountId: string, info: SignIns | null) => void;
}) {
  const { modal, message } = App.useApp();
  const base = `/api/people/${encodeURIComponent(accountId)}`;
  const [rev, setRev] = useState(0);
  const [info, setInfo] = useState<SignIns | null>(null);
  const [busy, setBusy] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    fetch(base + "/sign-ins", { credentials: "same-origin", headers: { accept: "application/json" },
                                signal: controller.signal })
      .then((r) => (r.ok ? r.json() : null))
      .then((body: SignIns | null) => {
        if (controller.signal.aborted) return;
        setInfo(body);
        onInfo(accountId, body);
      })
      .catch(() => undefined);
    return () => controller.abort();
  }, [base, rev]);
  const data = { data: info, reload: () => setRev((n) => n + 1) };
  const linked = info?.linked ?? [];
  if (!linked.length) return null;

  async function unlink(provider: string, linkedEmail: string) {
    const info = data.data!;
    const label = PROVIDER_NAMES[provider] ?? "Single sign-on";
    // Only ways that work now count: a provider no longer set up here is no way in.
    const last = !info.password && !info.linked.some((l) => l.provider !== provider && l.usable !== false);
    const foreign = info.linked.some((l) => l.provider === provider && !l.matches);
    const what = `${label}${linkedEmail ? ` (${linkedEmail})` : ""}`;
    const ok = await new Promise<boolean>((resolve) =>
      modal.confirm({
        title: last ? `Unlink ${name}'s only way to sign in?` : `Unlink ${what}?`,
        content: (
          <Space direction="vertical">
            <Text>Anyone signed in with {what} is signed out, and it no longer signs in as {name}.
              {foreign && ` ${name}'s API keys and assistant connections stop too, because whoever owns it could have made them.`}</Text>
            {last && (info.google_org
              ? <Text strong>It's {name}'s only way to sign in. They sign in with Google as {email} next time, which links their own Google account.</Text>
              : <Text strong>It's {name}'s only way to sign in, so they can't sign in until you switch them back to a password. That gives you a one-time link to send them.</Text>)}
          </Space>
        ),
        okText: last ? "Unlink anyway" : "Unlink",
        okButtonProps: { danger: true },
        onOk: () => resolve(true),
        onCancel: () => resolve(false),
      }));
    if (!ok) return;
    setBusy(provider);
    const send = () => fetch(`${base}/identity-links/${encodeURIComponent(provider)}${last ? "?last=true" : ""}`, {
      method: "DELETE", credentials: "same-origin", headers: { accept: "application/json" } });
    try {
      let r = await send();
      if (r.status === 403) {
        const body = await r.json().catch(() => ({}));
        if (body?.detail?.code === "reauth_required") {
          if (!(await confirmItsYou(body.detail.reauth ?? {}))) return;
          r = await send();
        }
      }
      if (!r.ok) {
        const body = await r.json().catch(() => ({}));
        throw new Error(body?.detail?.message || `The server answered ${r.status}.`);
      }
      message.success(last && !info.google_org
        ? `${label} unlinked. Switch ${name} back to a password so they can sign in.`
        : `${label} unlinked from ${name}.`);
      data.reload();
      onChanged();
    } catch (err) {
      message.error((err as Error).message);
    } finally {
      setBusy("");
    }
  }

  return (
    <div className="hz-linked-sign-ins" data-testid="person-linked-sign-ins" style={{ marginTop: 12 }}>
      <Text type="secondary">Linked sign-ins</Text>
      {linked.map((l) => (
        <div key={l.provider} style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 6 }}>
          <span style={{ flex: 1, minWidth: 0 }}>
            {PROVIDER_NAMES[l.provider] ?? "Single sign-on"}{l.email ? ` (${l.email})` : ""}
            {!l.matches && (
              <Tooltip title={`Not ${name}'s email. Whoever owns this account signs in as ${name}.`}>
                <span tabIndex={0} style={{ marginInlineStart: 10 }} data-testid="person-link-mismatch"><StatusDot color="gold" label="Different email" /></span>
              </Tooltip>
            )}
          </span>
          <Button size="small" loading={busy === l.provider} disabled={!!busy}
            onClick={() => void unlink(l.provider, l.email)}>
            Unlink
          </Button>
        </div>
      ))}
    </div>
  );
}
