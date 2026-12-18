# Email without a stored password (SES with the AWS role, Gmail / Microsoft 365 with OAuth)

## Problem
Workflow, list and alert email goes out only over SMTP. On AWS that means an SES
SMTP password, which is always made from an IAM user's long-lived access key. A
deployment's security review flagged exactly that key: the hub already runs with an
ECS task role, yet a separate IAM user and key exist only so email can be sent.
Teams on Google Workspace or Microsoft 365 are in the same position with app
passwords, and Microsoft is retiring password sign-in for SMTP.

## Why now
The key was flagged in a security review, and the fix is cheap: boto3 and the
default credential chain are already in use (Secrets Manager, Bedrock), and the email
channel already sends through the Gmail API and Microsoft Graph with OAuth.

## What should happen
- `HUBZOID_EMAIL_DELIVERY=ses`: send through the SES v2 API with whatever the
  boto3 default chain finds (task role, instance role, pod identity). Hubzoid never
  reads or passes AWS keys.
- `HUBZOID_EMAIL_DELIVERY=mailbox`: send from a Gmail or Microsoft 365 mailbox the
  operator connected with OAuth, reusing the email channel's consent and token store.
  An email channel can be outbound only.
- Everything that makes owner email safe today stays: the recipient is fixed by
  Hubzoid (owner, declared list, alert target), each send is a durable record, an
  accepted message is never sent twice, an uncertain one is never resent.
- Acceptance means the provider's own success: SMTP 250, SES MessageId, Gmail
  message id, Graph 202. Anything else after the request left is `ambiguous`.

Reference: Agno's `AWSSESTool` uses the same credential model (boto3 default chain)
but SES v1 with a text body, SDK retries and a model-chosen recipient; its
`GmailTools` lets the model set To/Cc/Bcc. Hubzoid keeps host-chosen recipients,
raw MIME, retries off and durable records.

## Scope and non-goals
- In: the two modes, shared rules for every transport (one plain recipient, a claimed
  attempt per delivery, replay from the record), alert emails that are never resent
  when their outcome is unknown, doctor, docs.
- Not in: isolating SES authority from agents that run on Bedrock with the same role
  (documented, doctor warns; needs a separate sender role); native Resend/SendGrid
  clients (SMTP covers them and they need a stored key anyway); a Gmail consent mode
  without `gmail.readonly`; the channel reply path's own acceptance rules.

## Open questions
- Whether a send-only Gmail consent (`gmail.send` alone) is worth a new connect mode.
- Whether doctor should call `sesv2.get_account` (network, needs `ses:GetAccount`).

## Definition of done
A hub with only a task role (no AWS keys, no SMTP password) runs a workflow whose
email reaches SES signed with the role's credentials; throttling, refusal, a 5xx and
a dropped connection each end in the documented state with one request or the
documented retries; a Gmail mailbox connected with OAuth sends the same email after
its token renews; `hubzoid doctor` names the credential kind.
