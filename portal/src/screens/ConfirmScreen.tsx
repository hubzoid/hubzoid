import { useState } from "react";
import { Alert, App, Button, Descriptions, Space, Tag, Typography } from "antd";
import { ApiError, newUserUsesGoogle, request, type ChangeRequest, type Hub, type Me } from "../api";
import { errorText, useData } from "../hooks/useData";
import { href, hrefWith, personHref } from "../hooks/useRoute";
import { LoadState, PageHeader } from "../components/common";
import { capabilityLabel, formatTime, humanize, relativeTime } from "../lib/format";
import { OneTimePassword, PasswordField, SignInDetails } from "./people/AccountDrawer";
import { passwordProblem } from "./people/password";

/** The one-time link a confirmed account came with, when it has no password. */
type SignInLink = { link?: string | null; expires_at?: number; link_error?: string };

const { Text, Paragraph } = Typography;

const SURFACES: Record<string, string> = {
  owui: "chat",
  web: "the web",
  api: "the API",
  mcp: "an MCP assistant",
  whatsapp: "WhatsApp",
  telegram: "Telegram",
  console: "Settings",
};

/**
 * Confirm or reject a change an agent proposed on your behalf. The server
 * shows it only to the person who proposed it, applies it only with the plan
 * hash shown here, and checks your access again when you confirm.
 */
export function ConfirmScreen({ id, hubs, me }: { id: string; hubs: Hub[]; me: Me }) {
  const { modal } = App.useApp();
  const data = useData<ChangeRequest>(`/change-requests/${encodeURIComponent(id)}`);
  const [password, setPassword] = useState("");
  const [touched, setTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [done, setDone] = useState<"confirmed" | "rejected" | null>(null);
  const [shownPassword, setShownPassword] = useState("");
  const [made, setMade] = useState<SignInLink>({});
  // Google sign-in was turned on after this page was opened.
  const [nowGoogle, setNowGoogle] = useState(false);

  const cr = data.data;
  if (!cr)
    return (
      <div className="panel">
        {data.status === 404 ? (
          <Alert
            type="warning"
            showIcon
            title="This change request isn’t available"
            description="Only the person who asked can confirm it. Ask the agent again if needed."
          />
        ) : (
          <LoadState error={data.error} retry={data.reload} />
        )}
      </div>
    );

  const plan = cr.plan;
  const account = plan.kind === "account";
  // Everyone here signs in with Google: there is no password to set.
  const google = nowGoogle || (me.sign_in?.method === "google" && newUserUsesGoogle(me.sign_in, "google"));
  const setsPassword = account && !google;
  const hubName = cr.hub_name || hubs.find((h) => h.key === cr.hub)?.name || cr.hub;
  const label = (p: string) => capabilityLabel(p, cr.labels);
  // The answer decides, not the setting this page was opened with: a link means
  // Google sign-in was turned off meanwhile and they set a password instead.
  const hasLink = made.link !== undefined || !!made.link_error;
  const person = plan.kind === "account" ? plan.email : plan.subject;
  const status = done ?? cr.status;
  const pending = status === "pending";
  // Compared with when the request was loaded; the server decides on confirm.
  const expired = pending && cr.expires * 1000 < (data.at ?? 0);

  async function confirm() {
    if (!cr) return;
    setTouched(true);
    if (setsPassword && passwordProblem(password)) return;
    setBusy(true);
    setError(null);
    try {
      const result = await request<SignInLink>(`/change-requests/${encodeURIComponent(cr.id)}/confirm`, {
        plan_hash: cr.plan_hash,
        ...(setsPassword ? { password } : {}),
      });
      if (setsPassword) setShownPassword(password);
      setMade(result ?? {});
      setPassword("");
      setDone("confirmed");
    } catch (e) {
      if (setsPassword && e instanceof ApiError && e.code === "google_sign_in") {
        setPassword("");
        setNowGoogle(true);
        return;
      }
      setError(e instanceof ApiError ? e : new ApiError(errorText(e), 0));
      data.reload();
    } finally {
      setBusy(false);
    }
  }

  function reject() {
    if (!cr) return;
    modal.confirm({
      title: "Reject this change?",
      content: "Nothing changes. The request can’t be used afterwards.",
      okText: "Reject",
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await request(`/change-requests/${encodeURIComponent(cr.id)}/reject`, {});
          setPassword("");
          setDone("rejected");
        } catch (e) {
          setError(e instanceof ApiError ? e : new ApiError(errorText(e), 0));
          data.reload();
        }
      },
    });
  }

  return (
    <>
      <PageHeader
        eyebrow="Confirm a change"
        title={account ? "Create an account" : "Change access"}
        description={`Proposed from ${SURFACES[cr.surface ?? ""] ?? humanize(cr.surface ?? "an agent")} ${relativeTime(cr.created)}.${
          pending && !expired ? " Nothing has changed yet." : ""
        }`}
      />
      <div className="panel">
        {status === "confirmed" && (
          <Alert
            type="success"
            showIcon
            title={account ? "Account created" : "Access updated"}
            description={
              <>
                {account ? (hasLink ? `${plan.kind === "account" ? plan.name : person} needs the link below to sign in.` : `${plan.kind === "account" ? plan.name : person} can now sign in${google ? ` with Google as ${person}` : ""}.`) : `The change for ${person} is in effect.`}{" "}
                <a href={personHref(person)}>Open their details</a>
              </>
            }
          />
        )}
        {status === "confirmed" && hasLink && (
          <SignInDetails email={person} password="" signIn="password" link={made.link ?? null} expiresAt={made.expires_at} linkError={made.link_error} />
        )}
        {pending && nowGoogle && (
          <Alert
            type="info"
            showIcon
            title="Not created yet"
            description="People here sign in with Google now, so this account needs no password. Choose Create account again."
          />
        )}
        {status === "confirmed" && shownPassword && <OneTimePassword password={shownPassword} />}
        {status === "rejected" && <Alert type="info" showIcon title="Rejected. Nothing changed." />}
        {(status === "expired" || expired) && (
          <Alert type="warning" showIcon title="This request expired" description="Nothing changed. Ask the agent again for a new link." />
        )}
        {status === "failed" && (
          <Alert type="error" showIcon title="This request could not be applied" description={cr.result || "Nothing changed. Ask the agent again."} />
        )}
        {status === "applying" && (
          <Alert type="warning" showIcon title="This request is being applied" description="Reload in a moment to see the result." />
        )}
        {error && <Alert type={error.certain ? "error" : "warning"} showIcon title={error.certain ? "Not applied" : "Couldn’t confirm the result"} description={error.message} />}
        {pending && !expired && cr.problem && (
          <Alert
            type="warning"
            showIcon
            title="This change can’t be applied as it stands"
            description={cr.problem}
          />
        )}

        <Descriptions
          size="small"
          column={1}
          style={{ marginTop: 16 }}
          items={[
            { key: "agent", label: "Agent", children: <a href={hrefWith(`/agents/${encodeURIComponent(cr.hub)}/access`, {})}>{hubName}</a> },
            {
              key: "person",
              label: "Person",
              children: (
                <span>
                  {plan.kind === "account" && <Text strong>{plan.name} </Text>}
                  <span className="identity">{person}</span>
                </span>
              ),
            },
            ...(plan.kind === "account"
              ? [{ key: "account", label: "Account", children: "New sign-in with the normal user role" }]
              : [
                  {
                    key: "current",
                    label: "Holds now",
                    children: cr.current?.length ? (
                      <Space wrap size={[6, 6]}>
                        {cr.current.map((p) => (
                          <Tag key={p}>{label(p)}</Tag>
                        ))}
                      </Space>
                    ) : (
                      <Text type="secondary">No direct access</Text>
                    ),
                  },
                ]),
            {
              key: "allow",
              label: "Allow",
              children: plan.grant.length ? (
                <Space wrap size={[6, 6]}>
                  {plan.grant.map((p) => (
                    <Tag key={p} color={cr.labels[p]?.sensitive ? "orange" : "blue"}>
                      {label(p)}
                    </Tag>
                  ))}
                </Space>
              ) : (
                <Text type="secondary">Nothing</Text>
              ),
            },
            ...(plan.kind === "access"
              ? [
                  {
                    key: "remove",
                    label: "Remove",
                    children: plan.revoke.length ? (
                      <Space wrap size={[6, 6]}>
                        {plan.revoke.map((p) => (
                          <Tag key={p} color="red">
                            {label(p)}
                          </Tag>
                        ))}
                      </Space>
                    ) : (
                      <Text type="secondary">Nothing</Text>
                    ),
                  },
                ]
              : []),
            { key: "expires", label: "Expires", children: <Text>{formatTime(cr.expires)}</Text> },
          ]}
        />
        {plan.kind === "access" && plan.revoke.includes("use_hub") && (
          <Alert
            type="warning"
            showIcon
            title={`Removing “${label("use_hub")}” removes every capability ${person} holds in ${hubName}`}
          />
        )}

        {pending && !expired && (
          <div className="section" style={{ marginTop: 16 }}>
            {account && google && (
              <Paragraph type="secondary" style={{ marginBottom: 8 }}>
                They sign in with Google as {person}. There is no password to set or share.
              </Paragraph>
            )}
            {setsPassword && (
              <>
                <Paragraph type="secondary" style={{ marginBottom: 8 }}>
                  Set their password here. The agent never sees it. It is shown once after the account is created.
                </Paragraph>
                <PasswordField id="confirm-password" value={password} onChange={setPassword} touched={touched} />
              </>
            )}
            <Space wrap>
              <Button type="primary" loading={busy} disabled={!!cr.problem} onClick={() => void confirm()}>
                {account ? "Create account" : "Apply change"}
              </Button>
              <Button disabled={busy} onClick={reject}>
                Reject
              </Button>
              <Button type="link" href={href("/people")}>
                Back to people
              </Button>
            </Space>
          </div>
        )}
      </div>
    </>
  );
}
