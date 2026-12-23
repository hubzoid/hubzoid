// Workspace settings > Sign-in (administrators): how people sign in, who must
// use two-step sign-in, and company sign-in through a SAML identity provider with SCIM.
import { useEffect, useState, type FormEvent } from "react";
import { Building2, Copy, KeyRound } from "lucide-react";
import { t } from "../i18n/en";
import { del, get, post, put } from "../lib/api";
import { describeError } from "../lib/errors";
import { toast } from "../components/toast";
import { Button, Field, Notice, PageSpinner } from "../components/ui";
import { useReauth } from "../components/Security";
import { Section } from "./SettingsFrame";

const D = t.directory;
const SAML_DOCS = "https://github.com/hubzoid/hubzoid/blob/main/docs/auth.md#company-sign-in-saml-and-scim";
const P = t.peopleSecurity;
const M = t.signInMethod;
const GOOGLE_DOCS = "https://github.com/hubzoid/hubzoid/blob/main/docs/auth.md#google";
const BACK = encodeURIComponent("/settings#/settings/sign-in");

type Provider = {
  id: string;
  name: string;
  enabled: boolean;
  idp: { idp_entity_id?: string; idp_sso_url?: string; metadata_url?: string | null };
  paste: { entity_id: string; acs_url: string; metadata_url: string; scim_url: string };
  scim_tokens: { id: string; name: string; prefix: string; created_at: number; revoked_at: number | null; last_used_at: number | null }[];
  people: { user_name: string; active: boolean }[];
};

export default function SignInSettings() {
  const reauth = useReauth();
  return (
    <div data-testid="sign-in-settings">
      {reauth.dialog}
      <Section title={M.title} description={M.help}>
        <Method run={reauth.run} />
      </Section>
      <Section title={P.mfaRule} description={P.mfaRuleHelp}>
        <MfaRule run={reauth.run} />
      </Section>
      <Section title={D.title} description={D.help}>
        <Directories run={reauth.run} />
      </Section>
    </div>
  );
}

type Run = <T>(action: () => Promise<T>) => Promise<T>;
const cancelled = (e: unknown) => (e as { code?: string })?.code === "reauth_cancelled";

type MethodInfo = {
  method: "any" | "google";
  google: boolean;
  linked: boolean;
  signed_in_with_google: boolean;
  people: number;
  outside_domains: number;
  google_only?: number;
  mismatched?: { id: string; email: string; provider: string; linked_email: string }[];
};

/** One way in for everyone. Turning Google on needs an administrator signed in
 *  with Google right now, so the steps to get there are offered one at a time. */
function Method({ run }: { run: Run }) {
  const [info, setInfo] = useState<MethodInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  // The method being confirmed: either change asks first, since each one
  // changes how everyone gets in.
  const [asking, setAsking] = useState<MethodInfo["method"] | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    get<MethodInfo>("/api/auth/sign-in-method").then(setInfo).catch((e) => setError(describeError(e)));
  }, []);
  if (error) return <Notice tone="error">{error}</Notice>;
  if (!info) return <PageSpinner />;
  const save = async (method: MethodInfo["method"]) => {
    setBusy(true);
    try {
      setInfo(await run(() => put<MethodInfo>("/api/auth/sign-in-method", { method })));
      setAsking(null);
      toast(M.done);
    } catch (e) {
      if (!cancelled(e)) toast(describeError(e), "error");
    } finally {
      setBusy(false);
    }
  };
  const link = () =>
    void run(() => post("/api/me/identity-links/check"))
      .then(() => location.assign(`/oauth/google/login?link=1&redirect=${BACK}`))
      .catch((e) => !cancelled(e) && toast(describeError(e), "error"));
  const chosen = asking ?? info.method;
  return (
    <div className="space-y-3 text-[13.5px]" data-testid="sign-in-method">
      <div role="radiogroup" aria-label={M.title} className="space-y-2">
        {(["any", "google"] as const).map((m) => (
          <label key={m} className="flex items-start gap-2">
            <input type="radio" name="sign-in-method" className="mt-1" checked={chosen === m}
              disabled={busy || (m === "google" && !info.google)}
              onChange={() => {
                setAsking(m === info.method ? null : m);
              }} />
            <span>
              <span className="text-ink">{M[m]}</span>
              <span className="block text-mute">{m === "any" ? M.anyHelp : M.googleHelp}</span>
            </span>
          </label>
        ))}
      </div>
      {!!info.mismatched?.length && (
        <Notice tone="warning" title={M.mismatchedTitle(info.mismatched.length)}>
          <p className="m-0">{M.mismatched}</p>
          <ul className="m-0 mt-1.5 list-none space-y-1 p-0" data-testid="mismatched-links">
            {info.mismatched.map((m) => (
              <li key={`${m.id}:${m.provider}`}>
                <a className="underline" href={`/settings#/people/${encodeURIComponent(m.email)}`}>
                  {M.mismatchedRow(m.email, m.provider === "google" ? "Google" : m.provider === "microsoft" ? "Microsoft" : "single sign-on", m.linked_email)}
                </a>
              </li>
            ))}
          </ul>
        </Notice>
      )}
      {!info.google && (
        <p className="m-0 text-mute">
          {M.unavailable}{" "}
          <a href={GOOGLE_DOCS} target="_blank" rel="noopener noreferrer" className="underline">{M.unavailableHow}</a>
        </p>
      )}
      {asking === "any" && (
        <Notice tone="info" title={M.backTitle}>
          <p className="m-0" data-testid="sign-in-back">{M.back}</p>
          {!!info.google_only && <p className="m-0 mt-1.5" data-testid="sign-in-no-password">{M.noPassword(info.google_only)}</p>}
          <div className="mt-2 flex gap-2">
            <Button size="sm" variant="primary" loading={busy} onClick={() => void save("any")}>{M.turnOff}</Button>
            <Button size="sm" variant="ghost" onClick={() => setAsking(null)}>{t.cancel}</Button>
          </div>
        </Notice>
      )}
      {asking === "google" && !info.signed_in_with_google && (
        <Notice tone="info">
          <p className="m-0">{info.linked ? M.signInFirst : M.linkFirst}</p>
          <div className="mt-2">
            {info.linked ? (
              <a className="hz-btn hz-btn-secondary hz-btn-sm no-underline" href={`/oauth/google/login?redirect=${BACK}`}>
                {M.signIn}
              </a>
            ) : (
              <Button size="sm" onClick={link}>{M.link}</Button>
            )}
          </div>
        </Notice>
      )}
      {asking === "google" && info.signed_in_with_google && (
        <Notice tone="info" title={M.confirmTitle}>
          <p className="m-0">{M.confirm(info.people)}</p>
          {info.outside_domains > 0 && <p className="m-0 mt-1.5 text-danger">{M.outside(info.outside_domains)}</p>}
          <p className="m-0 mt-1.5">{M.personal}</p>
          <div className="mt-2 flex gap-2">
            <Button size="sm" variant="primary" loading={busy} onClick={() => void save("google")}>{M.turnOn}</Button>
            <Button size="sm" variant="ghost" onClick={() => setAsking(null)}>{t.cancel}</Button>
          </div>
        </Notice>
      )}
    </div>
  );
}

function MfaRule({ run }: { run: Run }) {
  const [policy, setPolicy] = useState<string | null>(null);
  useEffect(() => {
    get<{ policy: string }>("/api/auth/mfa/policy").then((r) => setPolicy(r.policy)).catch(() => setPolicy("none"));
  }, []);
  if (!policy) return <PageSpinner />;
  const choose = async (next: string) => {
    try {
      const r = await run(() => put<{ policy: string }>("/api/auth/mfa/policy", { policy: next }));
      setPolicy(r.policy);
      toast(P.done);
    } catch (e) {
      if (!cancelled(e)) toast(describeError(e), "error");
    }
  };
  return (
    <div role="radiogroup" aria-label={P.mfaRule} className="space-y-2 text-[13.5px]" data-testid="mfa-policy">
      {(["none", "admins", "all"] as const).map((p) => (
        <label key={p} className="flex items-center gap-2">
          <input type="radio" name="mfa-policy" checked={policy === p} onChange={() => void choose(p)} />
          {P[p]}
        </label>
      ))}
    </div>
  );
}

function CopyRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="text-[13px]">
      <div className="text-mute">{label}</div>
      <div className="mt-0.5 flex items-center gap-2">
        <code className="select-all break-all rounded bg-sunken px-2 py-0.5 text-[12.5px] text-ink">{value}</code>
        <button type="button" className="hz-icon-btn" aria-label={`${t.security.copyKey}: ${label}`}
          onClick={() => void navigator.clipboard.writeText(value).then(() => toast(t.security.copied), () => toast(t.security.copyFailed, "error"))}>
          <Copy size={13} aria-hidden />
        </button>
      </div>
    </div>
  );
}

function Directories({ run }: { run: Run }) {
  const [data, setData] = useState<{ available: boolean; why: string; providers: Provider[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [token, setToken] = useState<string | null>(null);
  const load = () => get<typeof data>("/api/auth/directories").then(setData).catch((e) => setError(describeError(e)));
  useEffect(() => {
    void load();
    const params = new URLSearchParams(location.hash.split("?")[1] ?? "");
    if (params.get("saml_test") === "ok") toast(D.tested(params.get("as") ?? ""));
  }, []);
  if (error) return <Notice tone="error">{error}</Notice>;
  if (!data) return <PageSpinner />;
  const act = async (fn: () => Promise<unknown>) => {
    try {
      await run(fn);
      await load();
    } catch (e) {
      if (!cancelled(e)) toast(describeError(e), "error");
    }
  };
  return (
    <div className="space-y-4 text-[13.5px]">
      {/* Not an error, and no install command: the server's own reason stays in
          its API answer and the docs say how (2.0.7 sweep). */}
      {!data.available && (
        <Notice tone="info">
          {D.unavailable}{" "}
          <a href={SAML_DOCS} target="_blank" rel="noopener noreferrer" className="underline">{D.unavailableHow}</a>
        </Notice>
      )}
      {token && (
        <Notice tone="success" title={D.tokenMade} onDismiss={() => setToken(null)}>
          <p className="m-0">{D.tokenOnce}</p>
          <CopyRow label="SCIM token" value={token} />
        </Notice>
      )}
      {data.providers.map((p) => (
        <div key={p.id} className="space-y-3 rounded-lg border border-line p-4" data-testid={`provider-${p.id}`}>
          <div className="flex flex-wrap items-center gap-2">
            <Building2 size={15} aria-hidden className="text-mute" />
            <strong className="font-medium text-ink">{p.name}</strong>
            <span className={p.enabled ? "text-success" : "text-mute"}>· {p.enabled ? D.on : D.off}</span>
            <span className="text-mute">· {D.people(p.people.filter((x) => x.active).length)}</span>
            <span className="flex-1" />
            <a className="hz-btn hz-btn-ghost hz-btn-sm no-underline"
              href={`/api/auth/saml/${encodeURIComponent(p.id)}/login?test=1&redirect=${encodeURIComponent("/settings#/settings/sign-in")}`}>
              {D.test}
            </a>
            <Button size="sm" variant={p.enabled ? "ghost" : "primary"}
              onClick={() => void act(() => post(`/api/auth/directories/${p.id}/${p.enabled ? "disable" : "enable"}`))}>
              {p.enabled ? D.turnOff : D.turnOn}
            </Button>
          </div>
          <details>
            <summary className="cursor-pointer text-[13px] text-accent-text">{D.paste}</summary>
            <div className="mt-2 space-y-2">
              <CopyRow label={D.entityId} value={p.paste.entity_id} />
              <CopyRow label={D.acsUrl} value={p.paste.acs_url} />
              <CopyRow label={D.scimUrl} value={p.paste.scim_url} />
              <p className="m-0 text-[12.5px] text-mute">{D.nameIdNote}</p>
            </div>
          </details>
          <div>
            <div className="hz-label">{D.tokens}</div>
            <ul className="m-0 list-none space-y-1 p-0">
              {p.scim_tokens.filter((x) => !x.revoked_at).map((x) => (
                <li key={x.id} className="flex items-center gap-2">
                  <KeyRound size={13} aria-hidden className="text-mute" />
                  <span>{x.name}</span>
                  <code className="text-[12px] text-mute">{x.prefix}…</code>
                  <Button size="sm" variant="ghost" onClick={() => void act(() => del(`/api/auth/directories/${p.id}/scim-tokens/${x.id}`))}>
                    {t.security.revoke}
                  </Button>
                </li>
              ))}
            </ul>
            <Button size="sm" className="mt-1" onClick={() => void run(() => post<{ token: string }>(`/api/auth/directories/${p.id}/scim-tokens`, { name: p.name }))
              .then((r) => { setToken(r.token); void load(); })
              .catch((e) => !cancelled(e) && toast(describeError(e), "error"))}>
              {D.newToken}
            </Button>
          </div>
        </div>
      ))}
      {adding ? (
        <AddProvider run={run} onDone={() => { setAdding(false); void load(); }} onCancel={() => setAdding(false)} />
      ) : (
        <Button icon={<Building2 size={14} aria-hidden />} onClick={() => setAdding(true)} disabled={!data.available}>
          {D.add}
        </Button>
      )}
    </div>
  );
}

function AddProvider({ run, onDone, onCancel }: { run: Run; onDone: () => void; onCancel: () => void }) {
  const [id, setId] = useState("okta");
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [xml, setXml] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await run(() => post("/api/auth/directories", { id: id.trim(), name: name.trim(), metadata_url: url.trim(), metadata_xml: xml }));
      onDone();
    } catch (err) {
      if (!cancelled(err)) setError(describeError(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <form onSubmit={submit} className="max-w-lg space-y-3 rounded-lg border border-line p-4" noValidate data-testid="add-provider">
      {error && <Notice tone="error">{error}</Notice>}
      <Field label={D.id} value={id} onChange={(e) => setId(e.target.value.toLowerCase())} help={D.idHint} />
      <Field label={D.name} value={name} onChange={(e) => setName(e.target.value)} help={D.nameHint} />
      <Field label={D.metadataUrl} value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://…/metadata" />
      <label className="block">
        <span className="hz-label">{D.metadataXml}</span>
        <textarea className="hz-input min-h-[90px] font-mono text-[12px]" value={xml} onChange={(e) => setXml(e.target.value)} />
      </label>
      <div className="flex justify-end gap-2">
        <Button variant="ghost" onClick={onCancel}>{t.cancel}</Button>
        <Button type="submit" variant="primary" loading={busy}>{D.save}</Button>
      </div>
    </form>
  );
}
