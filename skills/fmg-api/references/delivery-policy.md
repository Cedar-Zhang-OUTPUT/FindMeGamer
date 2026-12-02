# Delivery protection and unsubscribe

Requires a backend implementing `GET /v1/email/delivery-policy`. A Skill update alone does not enable protection. If the endpoint is unavailable, stop new sending and ask the administrator to finish the upgrade; do not bypass the check.

```sh
fmg email delivery-policy
fmg email delivery-policy --recipient creator@example.com
```

These commands require `email:send` and are read-only. They cannot resume a mailbox, clear a provider hold or restore a suppressed address.

## Shared daily budget

All mailboxes and Agents share 500 transport attempts per Beijing calendar day (Asia/Shanghai). Individual emails, batch recipients, replies and retries use the same budget. Failed and unknown attempts count; replaying the original idempotency key does not create another attempt. A crash after reservation may conservatively consume a slot. Do not interpret the limit as 500 per mailbox or as a deliverability guarantee.

When the budget is exhausted, honor the server's next-day retry time and retain the original task and idempotency keys. Do not switch mailboxes, clone tasks or create new keys to bypass it. Midnight does not clear authentication, provider or administrator holds. The existing server-selected 8/9/10 second pacing still applies.

## Mandatory company identity and postal address

The user requires every outgoing message from every mailbox to visibly contain this exact company name and full postal address, including individual sends, fixed/custom templates, batch recipients, replies and retry drafts:

```text
HONG KONG SHICHU CULTURE TECHNOLOGY CO., LIMITED
Unit 127, Room 701, 7/F, Tower B, New Mandarin Plaza, 14 Science Museum Road, Tsim Sha Tsui, Kowloon, Hong Kong
```

Place it in the current message's closing/signature above the server-generated unsubscribe footer. Preserve the wording; line wrapping is allowed. It must be visible in the plain-text body and in HTML when present, not only in quoted history, an attachment, an image or hidden markup. Do not append duplicates when the complete block is already present.

For Agent-authored custom drafts, include the block before requesting a preview. Check every recipient's complete frozen preview before sending or starting a batch; do not assume a template name or `send_ready=true` proves that this information is present. If a registered template or frozen preview lacks the block, stop that send and arrange a compliant template/new preview and approval. Do not bypass this check by switching template type or editing an approved snapshot. Reconcile sent, unknown and in-flight recipients before replacing any draft; this requirement does not authorize replaying them.

This is an Agent-maintained content requirement. The current backend automatically appends unsubscribe content, but does not automatically append or enforce this postal address. Keep the company block and unsubscribe footer together; neither replaces the other.

## Mandatory unsubscribe

Every new preview includes a visible unsubscribe footer in plain text and, when present, HTML, plus mail-client one-click unsubscribe headers. This includes fixed templates, custom text, batch drafts and replies. Review the complete frozen preview, including footer, before obtaining sending approval. Never remove or replace the footer or alter the MIME headers.

Opening the unsubscribe URL only displays confirmation; it must not unsubscribe on a GET or link scan. A confirmation POST or the provider's one-click POST records a global suppression shared by all mailboxes. Queued and retry sends must honor that suppression at the final send boundary. An SMTP transaction already in flight cannot be recalled. Agents cannot automatically re-subscribe someone or bypass suppression by using a different mailbox.

Old approved drafts without the required footer require a new preview and new approval; the service must not silently rewrite them. First reconcile existing receipts: exclude sent/accepted, unknown and in-flight recipients. Only verified never-attempted recipients or separately authorized confirmed failures may enter a replacement draft.

## Failure handling

- Daily budget exhausted: wait until the server-provided reset, preserving identity and approval state.
- SMTP 535 / sender hold: stop that mailbox and request administrator review. Do not try the next recipient or another credential automatically.
- Provider hold (including Gmail 421-4.7.28 evidence): stop further recipients covered by that provider hold across mailboxes; request administrator review.
- Nonexistent address or unsubscribe suppression: exclude from all future sending. Do not retry or change the mailbox.
- Provider-delayed DSN: the provider may still deliver the existing message; do not resubmit it.
- Unknown transport result: reconcile receipts and Sent records; never automatically resend.
- Explicit terminal temporary failure: only the bounded server retry mechanism may retry with increasing delays. Do not implement an Agent-side 30-second retry loop.

A `sent` receipt means the provider accepted transport, not Inbox delivery. Sent-copy failure is separate from transport and never authorizes another send. Absence of a bounce does not prove delivery.
