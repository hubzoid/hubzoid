# Send hub email through the Amazon SES API, with the host's role

Hubzoid sends email only over SMTP. On Amazon SES, SMTP needs a password made from an IAM user's long-lived access key, so a hub on ECS, EC2 or Lambda can't send with the role it already has.

Proposal: add `HUBZOID_EMAIL_DELIVERY=ses`, which sends the same message through the SES v2 API (`SendEmail`, raw content) using boto3's default credentials. The sender stays `HUBZOID_SMTP_FROM`, the region comes from `HUBZOID_SES_REGION`, and the recipient checks, delivery records and retry rules stay as they are. `smtp` stays the default, and boto3 is already a dependency.

We have a tested implementation ready (about 120 lines plus tests) and can open it as a PR if you want it.
