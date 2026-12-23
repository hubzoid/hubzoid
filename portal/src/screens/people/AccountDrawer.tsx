import { useCallback, useId, useMemo, useState } from "react";
import {
  Alert,
  App,
  Button,
  Checkbox,
  Drawer,
  Input,
  Space,
  Tooltip,
  Typography,
} from "antd";
import { Check, Copy, KeyRound, Link2 } from "lucide-react";
import {
  type ApiError,
  request,
  type AccountCreatedWithLink,
  type AccountGranted,
  type Hub,
  type Me,
  type Permission,
  type SignIn,
  type SignInLink,
  type SignInOptions,
  shareableLink,
  newUserUsesGoogle,
  usesSignInLinks,
} from "../../api";
import { useCatalogs } from "../../hooks/useCatalogs";
import { hrefWith, personHref, useNavigationGuard } from "../../hooks/useRoute";
import { USE_HUB, capabilityLabel, formatTime, groupCapabilities, isGrantable } from "../../lib/format";
import { emptyRow, lockFor, orderCapabilities, toggle, type Lock } from "../access/plan";
import { CapabilityGroup, HelpText, HelpToggle } from "../access/AccessParts";
import { CapabilityPicker, EMPTY_VIEW, type PickerView } from "../access/CapabilityPicker";
import { generatePassword, passwordProblem } from "./password";
import { asApiError, emailProblem, googleDomainProblem, partialDetail, unchangedText } from "./accountRules";

const { Text, Title, Paragraph } = Typography;

export function PasswordField({
  id,
  value,
  onChange,
  touched,
}: {
  id: string;
  value: string;
  onChange: (v: string) => void;
  touched?: boolean;
}) {
  const problem = touched ? passwordProblem(value) : null;
  return (
    <div className="field">
      <label className="field-label" htmlFor={id}>
        Password
      </label>
      <Space.Compact style={{ width: "100%" }}>
        <Input.Password
          id={id}
          autoComplete="new-password"
          value={value}
          status={problem ? "error" : undefined}
          onChange={(e) => onChange(e.target.value)}
        />
        <Button icon={<KeyRound size={16} />} onClick={() => onChange(generatePassword())}>
          Generate
        </Button>
      </Space.Compact>
      <Text type={problem ? "danger" : "secondary"} className="field-help">
        {problem ?? "Shown once after saving so you can share it. It isn't stored."}
      </Text>
    </div>
  );
}

/** Shows a password once, with Copy. The caller clears it when closing. */
export function OneTimePassword({ password }: { password: string }) {
  const { message } = App.useApp();
  async function copy() {
    try {
      await navigator.clipboard.writeText(password);
      message.success("Password copied.");
    } catch {
      message.warning("Couldn’t copy. Select the password and copy it yourself.");
    }
  }
  return (
    <div className="field">
      <label className="field-label" htmlFor="one-time-password">
        Password
      </label>
      <Space.Compact style={{ width: "100%" }}>
        <Input id="one-time-password" readOnly value={password} className="identity" />
        <Button icon={<Copy size={16} />} onClick={() => void copy()}>
          Copy
        </Button>
      </Space.Compact>
      <Text type="secondary" className="field-help">
        Copy and share privately. It won’t be shown again.
      </Text>
    </div>
  );
}

/** Shows a one-time sign-in link once, with Copy and when it expires. The
 *  caller drops it when closing; the server keeps only a digest. */
export function OneTimeLink({ link, expiresAt }: { link: string; expiresAt?: number }) {
  const { message } = App.useApp();
  const url = shareableLink(link);
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
    } catch {
      message.warning("Couldn’t copy. Select the link and copy it yourself.");
    }
  }
  return (
    <div className="field">
      <label className="field-label" htmlFor="one-time-link">
        One-time sign-in link
      </label>
      <Space.Compact style={{ width: "100%" }}>
        <Input id="one-time-link" readOnly value={url} className="identity" onFocus={(e) => e.target.select()} />
        <Button type="primary" icon={copied ? <Check size={16} /> : <Copy size={16} />} onClick={() => void copy()}>
          {copied ? "Copied" : "Copy sign-in link"}
        </Button>
      </Space.Compact>
      <Text type="secondary" className="field-help">
        Copy and share privately. Shown only once.{expiresAt ? ` Expires ${formatTime(expiresAt)}.` : ""}
      </Text>
    </div>
  );
}

/**
 * How a new user signs in: a password (typed or generated), or "Google
 * sign-in only" beside it. Google is offered only when the chat app attaches a
 * Google sign-in to an existing account by email; otherwise the choice is
 * shown disabled with a short hint. Choosing Google hides the password.
 */
export function NewUserSignIn({
  signIn,
  onSignIn,
  options,
  password,
  onPassword,
  touched,
  id,
  links,
}: {
  signIn: SignIn;
  onSignIn: (v: SignIn) => void;
  options?: SignInOptions;
  password: string;
  onPassword: (v: string) => void;
  touched?: boolean;
  id: string;
  /** Hubzoid accounts: they set their own password with a one-time link. */
  links?: boolean;
}) {
  const available = !!options?.google;
  const google = newUserUsesGoogle(options, signIn);
  const domains = options?.google_domains?.filter(Boolean) ?? [];
  const problem = touched && !google && !links ? passwordProblem(password) : null;
  if (options?.method === "google") {
    return (
      <div className="field">
        <div className="field-label">Sign-in</div>
        <Text type="secondary" className="field-help" id={id}>
          They sign in with Google using this email{domains.length ? ` (${domains.join(", ")} only)` : ""}. Nothing to share.
        </Text>
      </div>
    );
  }
  const choice = (
    <Checkbox
      checked={google}
      disabled={!available}
      onChange={(e) => onSignIn(e.target.checked ? "google" : "password")}
    >
      Google sign-in only
    </Checkbox>
  );
  return (
    <div className="field">
      <div className="field-label-row">
        <label className="field-label" htmlFor={id}>
          {links && !google ? "Sign-in" : "Password"}
        </label>
        {available ? (
          choice
        ) : (
          <Tooltip
            title={
              links
                ? "Needs Google sign-in set up here, with OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true."
                : "Needs Google sign-in set up for this deployment, with OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true."
            }
          >
            <span>{choice}</span>
          </Tooltip>
        )}
      </div>
      {google ? (
        <Text type="secondary" className="field-help">
          Use Google with this email{domains.length ? ` (${domains.join(", ")} only)` : ""}. No password to share.
        </Text>
      ) : links ? (
        <Text type="secondary" className="field-help hz-inline-help" id={id}>
          <Link2 size={14} aria-hidden /> <span>Copy a sign-in link after saving. They use it to set a password.</span>
        </Text>
      ) : (
        <>
          <Space.Compact style={{ width: "100%" }}>
            <Input.Password
              id={id}
              autoComplete="new-password"
              value={password}
              status={problem ? "error" : undefined}
              onChange={(e) => onPassword(e.target.value)}
            />
            <Button icon={<KeyRound size={16} />} onClick={() => onPassword(generatePassword())}>
              Generate
            </Button>
          </Space.Compact>
          <Text type={problem ? "danger" : "secondary"} className="field-help">
            {problem ?? "After saving, copy their sign-in details to send them."}
          </Text>
        </>
      )}
    </div>
  );
}

/** After a try with no answer: the account found now may be the one it made. */
export function AttemptPassword({ password }: { password: string }) {
  return (
    <>
      <Paragraph style={{ margin: 0 }}>
        It may be the account your earlier attempt created. If so, it signs in with the password you set:
      </Paragraph>
      <OneTimePassword password={password} />
    </>
  );
}

/** Add user found an account that already existed and gave it the access. The
 *  account itself is untouched. An invitation nobody has used can get a new
 *  link here, on request, because it stops the one sent before. */
export function AccessGiven({
  granted,
  access,
  attempt,
  onOpen,
}: {
  granted: AccountGranted;
  access: string;
  /** An earlier try here had no answer, so this may be the account it made:
   *  the password that try set, or "" when accounts use one-time links. */
  attempt?: string;
  /** Closes the drawer when their profile opens. */
  onOpen: () => void;
}) {
  const [link, setLink] = useState<SignInLink | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  // A lost answer: the link may have been made, and the one before it stopped.
  const [unsure, setUnsure] = useState(false);
  const name = granted.name || granted.subject;
  async function renew() {
    setBusy(true);
    setError(null);
    try {
      setLink(await request<SignInLink>(`/accounts/${encodeURIComponent(granted.subject)}/invitation`, {}));
    } catch (e) {
      const err = asApiError(e);
      setError(err);
      if (!err.certain) setUnsure(true);
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <Alert
        type="success"
        showIcon
        title={`${name} already had an account and now has access`}
        description={`${access}${granted.can_renew_invitation || attempt !== undefined ? "" : " How they sign in hasn’t changed."}`}
      />
      {!!attempt && <AttemptPassword password={attempt} />}
      {granted.can_renew_invitation && (link?.link ? (
        <>
          <Paragraph style={{ margin: 0 }}>Send this link so they can set a password and sign in.</Paragraph>
          <OneTimeLink link={link.link} expiresAt={link.expires_at} />
        </>
      ) : (
        <>
          <Paragraph style={{ margin: 0 }}>
            {unsure
              ? "The earlier link may have stopped working. Make a new one to send them."
              : "They haven’t signed in yet. If the earlier link has expired or is lost, make a new one. It replaces the earlier link."}
          </Paragraph>
          <div>
            <Button icon={<Link2 size={16} />} loading={busy} onClick={() => void renew()}>
              Make a new sign-in link
            </Button>
          </div>
        </>
      ))}
      {error && (
        <Alert type="error" showIcon title={unsure ? "Couldn’t confirm the new link" : "No new link was made"} description={error.message} />
      )}
      <a href={personHref(granted.subject)} onClick={onOpen}>
        View profile
      </a>
    </>
  );
}

/**
 * The sign-in details to share once an account exists: the chat address, the
 * email and, for a password account, the password with Copy. Nothing here is
 * stored; the caller drops the password when the drawer closes.
 */
export function SignInDetails({
  email,
  password,
  signIn,
  link,
  expiresAt,
  linkError,
}: {
  email: string;
  password: string;
  signIn: SignIn;
  /** Hubzoid accounts: the one-time link to set their password. */
  link?: string | null;
  expiresAt?: number;
  linkError?: string;
}) {
  const { message } = App.useApp();
  const chat = `${window.location.origin}/`;
  if (signIn === "google")
    return (
      <Paragraph style={{ margin: 0 }}>
        They sign in at <Text className="identity">{chat}</Text> with Google as{" "}
        <Text className="identity">{email}</Text>. There is no password to share.
      </Paragraph>
    );
  if (link || linkError || (!password && link !== undefined))
    return (
      <>
        <Paragraph style={{ margin: 0 }}>
          Send this link so they can set a password and sign in.
        </Paragraph>
        {link ? (
          <OneTimeLink link={link} expiresAt={expiresAt} />
        ) : (
          <Alert
            type="warning"
            showIcon
            title="The sign-in link couldn’t be made"
            description={linkError || "Open the user’s profile and choose Reset password."}
          />
        )}
      </>
    );
  async function copyAll() {
    try {
      await navigator.clipboard.writeText(`Sign in at ${chat}\nEmail: ${email}\nPassword: ${password}`);
      message.success("Sign-in details copied.");
    } catch {
      message.warning("Couldn’t copy. Copy the email and password yourself.");
    }
  }
  return (
    <>
      <Paragraph style={{ margin: 0 }}>
        They sign in at <Text className="identity">{chat}</Text> as <Text className="identity">{email}</Text>.
      </Paragraph>
      <OneTimePassword password={password} />
      <div>
        <Button icon={<Copy size={16} />} onClick={() => void copyAll()}>
          Copy sign-in details
        </Button>
      </div>
    </>
  );
}

type Step = "edit" | "review" | "done" | "granted" | "exists" | "partial" | "uncertain" | "failed";

/** Add user from People: a new account with initial access in agents the viewer manages. */
export function AccountDrawer({
  open,
  me,
  hubs,
  onClose,
  onCreated,
}: {
  open: boolean;
  me: Me;
  hubs: Hub[];
  onClose: () => void;
  onCreated: () => void;
}) {
  const { modal } = App.useApp();
  const [step, setStep] = useState<Step>("edit");
  const [busy, setBusy] = useState(false);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  // Optional: the number their WhatsApp and Telegram messages come from.
  const [phone, setPhone] = useState("");
  const [signIn, setSignIn] = useState<SignIn>("password");
  const [password, setPassword] = useState("");
  const [selected, setSelected] = useState<Record<string, string[]>>({});
  // Agent sections and their optional capability groups start collapsed.
  const [openKeys, setOpenKeys] = useState<string[]>([]);
  // Per agent: open groups, and groups showing what isn't set up there.
  const [views, setViews] = useState<Record<string, PickerView>>({});
  const [aboutOpen, setAboutOpen] = useState(false);
  const aboutId = useId();
  const flip = (key: string) =>
    setOpenKeys((keys) => (keys.includes(key) ? keys.filter((k) => k !== key) : [...keys, key]));
  const [touched, setTouched] = useState(false);
  const [failure, setFailure] = useState<ApiError | null>(null);
  // A retry of "grant access" that failed, shown under the outcome it retried.
  const [retryError, setRetryError] = useState<ApiError | null>(null);
  const [created, setCreated] = useState<AccountCreatedWithLink | null>(null);
  // They already had an account, and the access chosen here was given to it.
  const [granted, setGranted] = useState<AccountGranted | null>(null);
  // The previous attempt's outcome was unknown: a duplicate now may be that attempt.
  const [afterUncertain, setAfterUncertain] = useState(false);

  const grantable = me.grantable ?? {};
  const options = me.sign_in;
  const google = newUserUsesGoogle(options, signIn);
  // Hubzoid accounts: no password is set here; they get a one-time link.
  const links = usesSignInLinks(me);
  // Agents this viewer manages, in the Console's order.
  const managed = hubs.filter((h) => h.key in grantable);
  const catalogs = useCatalogs(managed.map((h) => h.key));

  const subject = email.trim().toLowerCase();
  // The person being added holds nothing yet.
  const row = emptyRow(subject);
  const emailIssue = emailProblem(email) ?? (google ? googleDomainProblem(subject, options) : null);
  const nameProblem = name.trim() ? null : "Enter their name.";
  const grants = useMemo(
    () =>
      Object.entries(selected).flatMap(([hub, perms]) =>
        perms.map((permission) => ({ hub, permission })),
      ),
    [selected],
  );
  const needsGrant = !me.org_admin && grants.length === 0;
  /** Why a capability can't be given here, from the same rules as Edit access
   *  for someone who holds nothing yet, plus this viewer's own ceiling. */
  const lockIn = (hub: string, p: Permission, chosen: string[]): Lock => {
    const allowed = grantable[hub] ?? [];
    const lock = lockFor(p.permission, row, { can_manage_admins: me.org_admin, grantable: allowed, viewer: me.subject }, chosen, p);
    if (lock || p.default === "included" || allowed.includes(p.permission)) return lock;
    return { label: "Outside your access", reason: "You can only give capabilities you hold in this agent yourself." };
  };
  // Chosen capabilities that can't be given now (the email, or the agent,
  // changed after they were picked). Marked in place and they block Review,
  // as in Edit access; clearing one is always allowed.
  const problems: Record<string, Record<string, string>> = {};
  for (const [hub, chosen] of Object.entries(selected)) {
    const catalog = catalogs[hub];
    if (!catalog) continue;   // still loading; the server checks again on save
    for (const permission of chosen) {
      const meta = catalog[permission];
      const lock = isGrantable(meta) ? lockIn(hub, meta!, chosen) : null;
      const problem = !isGrantable(meta)
        ? "No longer available in this agent, so it can’t be given. Clear it to continue."
        : lock && lock.label !== "Required" ? lock.reason : null;
      if (problem) problems[hub] = { ...problems[hub], [permission]: problem };
    }
  }
  const problemCount = Object.values(problems).reduce((n, p) => n + Object.keys(p).length, 0);
  /** Open every agent and group that holds a problem, so none is hidden. */
  function showProblems() {
    const agents = Object.keys(problems).filter((hub) => Object.keys(problems[hub]).length);
    setOpenKeys((keys) => [...new Set([...keys, ...agents.map((hub) => `agent:${hub}`)])]);
    setViews((all) => {
      const next = { ...all };
      for (const hub of agents) {
        const keys = groupCapabilities(Object.values(catalogs[hub] ?? {}), [])
          .filter((g) => g.items.some((p) => problems[hub][p.permission]))
          .map((g) => g.key);
        const v = next[hub] ?? EMPTY_VIEW;
        next[hub] = { ...v, open: [...new Set([...v.open, ...keys])] };
      }
      return next;
    });
  }
  const invalid = !!(emailIssue || nameProblem || (!google && !links && passwordProblem(password)) || needsGrant || problemCount);
  // Unsaved input exists only before saving; after a result there is nothing to lose.
  const dirty =
    (step === "edit" || step === "review") && (!!email || !!name || !!password || grants.length > 0);

  const reset = useCallback(() => {
    setStep("edit");
    setBusy(false);
    setEmail("");
    setName("");
    setPhone("");
    setSignIn("password");
    setPassword("");
    setSelected({});
    setOpenKeys([]);
    setViews({});
    setAboutOpen(false);
    setTouched(false);
    setFailure(null);
    setRetryError(null);
    setCreated(null);
    setGranted(null);
    setAfterUncertain(false);
  }, []);
  const guard = useMemo(
    () => (open ? { dirty, busy, discard: reset } : null),
    [open, dirty, busy, reset],
  );
  useNavigationGuard(guard);

  function finish() {
    reset(); // drops the password from memory
    onClose();
  }

  function close() {
    if (busy) return;
    if (!dirty) {
      finish();
      return;
    }
    modal.confirm({
      title: "Discard this user?",
      content: "Nothing has been created yet. What you entered will be lost.",
      okText: "Discard",
      okButtonProps: { danger: true },
      cancelText: "Keep editing",
      onOk: finish,
    });
  }

  /** Agents granted before a later one failed need no retry: drop them. */
  function keepUngranted(e: unknown): ApiError {
    const err = asApiError(e);
    const done = (err.data.granted ?? {}) as Record<string, string[]>;
    if (Object.keys(done).length)
      setSelected((all) => Object.fromEntries(Object.entries(all).filter(([h]) => !(h in done))));
    return err;
  }

  async function save() {
    setBusy(true);
    setRetryError(null);
    try {
      const result = await request<AccountCreatedWithLink>("/accounts", {
        email: subject,
        name: name.trim(),
        sign_in: google ? "google" : "password",
        ...(google || links ? {} : { password }),
        ...(phone.trim() ? { phone: phone.trim() } : {}),
        grants,
      });
      setCreated(result);
      setFailure(null);
      setStep("done");
    } catch (e) {
      const err = asApiError(e);
      setFailure(err);
      // They already have an account: give it the access just reviewed. Their
      // account and how they sign in stay as they are.
      if (err.code === "account_exists" && grants.length) {
        try {
          setGranted(await request<AccountGranted>("/accounts/grant", { email: subject, grants }));
          setFailure(null);
          setStep("granted");
          return;
        } catch (e2) {
          setRetryError(keepUngranted(e2));
        }
      }
      // A sign-up awaiting approval (409 pending, #208) is the same dead end:
      // the account exists, so the way on is that person's page.
      if (err.code === "account_exists" || err.code === "pending") setStep("exists");
      else if (err.code === "partial") setStep("partial");
      else if (!err.certain) {
        setAfterUncertain(true);
        setStep("uncertain");
      } else setStep("failed");
    } finally {
      setBusy(false);
      onCreated(); // refresh People: something may have changed
    }
  }

  /** Grant the chosen access to the account a partial create made. Never
   *  creates a second account, and never touches an account made elsewhere. */
  async function grantExisting() {
    setBusy(true);
    setRetryError(null);
    try {
      const result = await request<AccountGranted>("/accounts/grant", { email: subject, grants });
      // The account was made here, with the password (or its link) still on screen.
      setCreated({
        ok: true,
        subject,
        name: name.trim(),
        grants: result.grants,
        sign_in: google ? "google" : "password",
        ...partialLink(failure),
      });
      setStep("done");
    } catch (e) {
      setRetryError(keepUngranted(e));
    } finally {
      setBusy(false);
      onCreated();
    }
  }

  const hubName = (key: string) => hubs.find((h) => h.key === key)?.name ?? key;
  const accessLine = (g: Record<string, string[]>) =>
    Object.keys(g).length ? `Access: ${Object.keys(g).map(hubName).join(", ")}.` : "No agent access was granted yet.";

  const title = busy
    ? "Saving…"
    : {
        edit: "Add user",
        review: "Review the new user",
        done: "User added",
        granted: "Access given",
        exists: "This user already exists",
        partial: "Account created, access not granted",
        uncertain: "Not confirmed",
        failed: "Nothing was created",
      }[step];

  const footer =
    step === "edit" ? (
      <Space className="drawer-actions">
        <Button onClick={close}>Cancel</Button>
        <Button
          type="primary"
          disabled={touched && invalid}
          onClick={() => {
            setTouched(true);
            if (problemCount) showProblems();
            if (!invalid) setStep("review");
          }}
        >
          Review
        </Button>
      </Space>
    ) : step === "review" ? (
      <Space className="drawer-actions">
        <Button disabled={busy} onClick={() => setStep("edit")}>Back</Button>
        <Button type="primary" loading={busy} onClick={() => void save()}>
          Create account
        </Button>
      </Space>
    ) : step === "exists" ? (
      <Space className="drawer-actions" wrap>
        <Button disabled={busy} onClick={finish}>Cancel</Button>
        {/* Agent administrators see only people in their agents: no dead end. */}
        {me.org_admin && (
          <Button type="primary" href={personHref(subject)} onClick={finish}>
            Edit this user
          </Button>
        )}
      </Space>
    ) : step === "partial" ? (
      <Space className="drawer-actions" wrap>
        <Button disabled={busy} onClick={finish}>Done</Button>
        {grants.length > 0 && (
          <Button type="primary" loading={busy} onClick={() => void grantExisting()}>
            Try again
          </Button>
        )}
      </Space>
    ) : step === "uncertain" ? (
      <Space className="drawer-actions" wrap>
        <Button disabled={busy} onClick={finish}>Done</Button>
        <Button type="primary" loading={busy} onClick={() => void save()}>
          Try again
        </Button>
      </Space>
    ) : step === "failed" ? (
      <Space className="drawer-actions">
        <Button onClick={() => setStep("edit")}>Back to the form</Button>
        <Button type="primary" onClick={finish}>
          Done
        </Button>
      </Space>
    ) : (
      <Space className="drawer-actions">
        {/* With a link still to copy, Copy sign-in link is the main action, not Done. */}
        <Button type={created?.link ? "default" : "primary"} onClick={finish}>
          Done
        </Button>
      </Space>
    );

  return (
    <Drawer
      title={title}
      aria-label={title}
      open={open}
      onClose={step === "edit" || step === "review" ? close : finish}
      size={520}
      closable={!busy}
      mask={{ closable: !busy }}
      keyboard={!busy}
      footer={footer}
      destroyOnHidden
    >
      <div className="drawer-body">
        {me.accounts_configured === false && (
          <Alert
            type="warning"
            showIcon
            title="Account management isn’t set up on this server"
            description="Accounts can't be created here until sign-in is set up for this deployment."
          />
        )}

        {step === "edit" && (
          <>
            <div className="field">
              <label className="field-label" htmlFor="account-name">
                Name
              </label>
              <Input
                id="account-name"
                autoFocus
                autoComplete="off"
                value={name}
                status={touched && nameProblem ? "error" : undefined}
                onChange={(e) => setName(e.target.value)}
              />
              <Text type={touched && nameProblem ? "danger" : "secondary"} className="field-help">
                {touched && nameProblem ? nameProblem : "Shown in the chat app and here."}
              </Text>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="account-email">
                Email address
              </label>
              <Input
                id="account-email"
                autoComplete="off"
                placeholder="name@example.com"
                value={email}
                status={touched && emailIssue ? "error" : undefined}
                onChange={(e) => setEmail(e.target.value)}
              />
              <Text type={touched && emailIssue ? "danger" : "secondary"} className="field-help">
                {touched && emailIssue ? emailIssue : "They sign in with this email. Access is granted to it."}
              </Text>
            </div>
            <div className="field">
              <label className="field-label" htmlFor="account-phone">
                Phone <Text type="secondary">(optional)</Text>
              </label>
              <Input
                id="account-phone"
                autoComplete="off"
                inputMode="tel"
                placeholder="+91 98000 00001"
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
              />
              <Text type="secondary" className="field-help">
                With the country code. Their WhatsApp and Telegram messages come from this number.{!me.org_admin && " It works in agents you manage until an organization administrator confirms it."}
              </Text>
            </div>
            <NewUserSignIn
              id="account-password"
              signIn={signIn}
              onSignIn={setSignIn}
              options={options}
              password={password}
              onPassword={setPassword}
              touched={touched}
              links={links}
            />

            <div className="section">
              {/* The same heading as Capabilities in Edit access. */}
              <div className="capabilities-heading">
                <Title level={2} style={{ fontSize: 16, margin: 0 }}>Initial access</Title>
                <HelpToggle label="initial access" open={aboutOpen} controls={aboutId} onToggle={() => setAboutOpen((o) => !o)} />
              </div>
              <HelpText id={aboutId} open={aboutOpen}>
                Choose what they can do in each agent you manage. Nothing is created until you review and confirm.
              </HelpText>
              {touched && needsGrant && (
                <Alert type="error" showIcon title="Choose access in at least one agent you manage." />
              )}
              {problemCount > 0 && (
                <Alert
                  type="error"
                  showIcon
                  title={
                    problemCount === 1
                      ? "One selected capability can’t be given. It is marked below."
                      : `${problemCount} selected capabilities can’t be given. They are marked below.`
                  }
                />
              )}
              {managed.length === 0 && <Text type="secondary">You don’t manage any agent.</Text>}
              {managed.map((hub) => {
                const catalog = catalogs[hub.key] ?? {};
                const chosen = selected[hub.key] ?? [];
                const agentKey = `agent:${hub.key}`;
                return (
                  <CapabilityGroup
                    key={hub.key}
                    id={`new-user-${hub.key}`}
                    className="capability-agent"
                    title={hub.name}
                    collapsible
                    open={openKeys.includes(agentKey)}
                    onToggle={() => flip(agentKey)}
                    // Included capabilities come with Use this agent and aren't counted.
                    selected={chosen.length}
                    unconfigured={chosen.filter((p) => catalog[p]?.available === false).length}
                    problems={Object.keys(problems[hub.key] ?? {}).length}
                  >
                    {/* The same list as Edit access (CapabilityPicker), one per agent. */}
                    <CapabilityPicker
                      idPrefix={`new-user-${hub.key}-`}
                      label={`Access to ${hub.name}`}
                      permissions={Object.values(catalog)}
                      isChecked={(p) =>
                        p.default === "included" ? chosen.includes(USE_HUB) : chosen.includes(p.permission)
                      }
                      lockOf={(p) => lockIn(hub.key, p, chosen)}
                      problems={problems[hub.key]}
                      onToggle={(p, on) =>
                        setSelected({ ...selected, [hub.key]: toggle(chosen, p.permission, on) })
                      }
                      view={views[hub.key] ?? EMPTY_VIEW}
                      onView={(v) => setViews((all) => ({ ...all, [hub.key]: v }))}
                    />
                  </CapabilityGroup>
                );
              })}
            </div>
          </>
        )}

        {step === "review" && (
          <div className="review">
            <Paragraph style={{ margin: 0 }}>
              <Text strong>{name.trim()}</Text> <Text type="secondary" className="identity">{subject}</Text>
            </Paragraph>
            <div className="section">
              <Text strong>New account</Text>
              <ul className="review-list">
                <li>
                  {google
                    ? "Normal user role, signs in with Google using this email"
                    : links
                      ? "Normal user role, sets their own password with a one-time sign-in link"
                      : "Normal user role, signs in with this email and the password you set"}
                </li>
                {phone.trim() && <li>Phone {phone.trim()}</li>}
              </ul>
            </div>
            <div className="section">
              <Text strong>Access</Text>
              {grants.length === 0 ? (
                <Paragraph type="secondary">No agent access yet (agents open to everyone still apply).</Paragraph>
              ) : (
                <ul className="review-list">
                  {Object.entries(selected)
                    .filter(([, perms]) => perms.length)
                    .map(([hub, perms]) => (
                      <li key={hub}>
                        {hubName(hub)}:{" "}
                        {orderCapabilities(perms, Object.keys(catalogs[hub] ?? {}))
                          .map((p) => capabilityLabel(p, catalogs[hub]))
                          .join(", ")}
                      </li>
                    ))}
                </ul>
              )}
            </div>
            {/* As in Edit access: sensitive capabilities get a second look. */}
            {grants.some((g) => catalogs[g.hub]?.[g.permission]?.sensitive) && (
              <Alert
                type="warning"
                showIcon
                title={`Sensitive: check ${name.trim() || "they"} should have ${
                  grants.filter((g) => catalogs[g.hub]?.[g.permission]?.sensitive).length === 1 ? "this" : "these"
                }: ${grants
                  .filter((g) => catalogs[g.hub]?.[g.permission]?.sensitive)
                  .map((g) => capabilityLabel(g.permission, catalogs[g.hub]))
                  .join(", ")}.`}
              />
            )}
            {!google && (
              <Alert
                type="info"
                showIcon
                title={
                  links
                    ? "The sign-in link is shown once after the account is created"
                    : "The password is shown once after the account is created"
                }
                description={
                  links
                    ? "Copy it then and share it with them directly. It works once and expires after 72 hours."
                    : "Copy it then and share it with them directly."
                }
              />
            )}
          </div>
        )}

        {step === "done" && created && (
          <>
            <Alert
              type="success"
              showIcon
              title={`${created.name} · ${created.subject}`}
              description={accessLine(created.grants)}
            />
            <SignInDetails
              email={created.subject}
              password={password}
              signIn={created.sign_in ?? signIn}
              {...linkProps(created, links)}
            />
            <a href={personHref(created.subject)} onClick={finish}>
              View user
            </a>
          </>
        )}

        {step === "granted" && granted && (
          <AccessGiven granted={granted} access={accessLine(granted.grants)} onOpen={finish}
            attempt={afterUncertain && !google ? (links ? "" : password) : undefined} />
        )}

        {step === "exists" && retryError && (
          <Alert type="error" showIcon title={retryError.data.granted ? "Access wasn’t granted everywhere" : "Access wasn’t granted"} description={retryError.message} />
        )}
        {step === "exists" && (
          <>
            <Alert
              type="info"
              showIcon
              title={failure?.code === "pending" ? `${subject} is awaiting approval` : `${subject} already has an account`}
              // The server's reason only when it adds something (awaiting approval).
              description={failure?.code !== "pending" && failure?.data.subject ? unchangedText(retryError) : failure?.message}
            />
            {/* Their details only for those who see everyone; Give access in each agent chosen. */}
            <Space wrap>
              {me.org_admin && (
                <a href={personHref(subject)} onClick={finish}>
                  View user
                </a>
              )}
              {Object.entries(selected)
                .filter(([, perms]) => perms.length)
                .map(([hub]) => (
                  <a
                    key={hub}
                    href={hrefWith(`/agents/${encodeURIComponent(hub)}/access`, { edit: subject })}
                    onClick={finish}
                  >
                    Give access in {hubName(hub)}
                  </a>
                ))}
            </Space>
            {afterUncertain && !google && !links && <AttemptPassword password={password} />}
            {afterUncertain && !google && links && (
              <Paragraph style={{ margin: 0 }}>
                It may be the account your earlier attempt created.{" "}
                {me.org_admin
                  ? "Open the user’s profile and choose Reset password."
                  : "Ask an Administrator to reset its password to make a sign-in link for them."}
              </Paragraph>
            )}
          </>
        )}

        {step === "partial" && failure && (
          <>
            <Alert type="warning" showIcon title="The account was created, but access wasn’t granted" description={partialDetail(failure)} />
            <SignInDetails
              email={subject}
              password={password}
              signIn={google ? "google" : "password"}
              {...linkProps(partialLink(failure), links)}
            />
          </>
        )}

        {step === "uncertain" && failure && (
          <Alert type="warning" showIcon title="Couldn’t confirm whether the account was created" description={failure.message} />
        )}

        {retryError && step === "partial" && (
          <Alert type="error" showIcon title="Access wasn’t granted" description={retryError.message} />
        )}

        {step === "failed" && failure && <Alert type="error" showIcon title="Nothing was created" description={failure.message} />}
      </div>
    </Drawer>
  );
}

/** The one-time link a partial create still made (the account exists). */
function partialLink(failure: ApiError | null) {
  const data = failure?.data ?? {};
  return {
    ...(typeof data.link === "string" || data.link === null ? { link: data.link as string | null } : {}),
    ...(typeof data.expires_at === "number" ? { expires_at: data.expires_at } : {}),
    ...(typeof data.link_error === "string" ? { link_error: data.link_error } : {}),
  };
}

/** SignInDetails props for a created account in link mode. */
function linkProps(
  result: { link?: string | null; expires_at?: number; link_error?: string },
  links: boolean,
) {
  if (!links) return {};
  return { link: result.link ?? null, expiresAt: result.expires_at, linkError: result.link_error };
}
