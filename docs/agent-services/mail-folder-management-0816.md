# Mailbox management and proactive identity verification — 0.8.16

Status: production deployed and smoke-tested on 2026-12-08; CLI and Skills release 0.8.16.

Adds mailbox-wide folder discovery, arbitrary-folder read-only listing/body reads,
previewed folder create/rename/empty-delete and batch native UID MOVE (1–100 IDs).
Chinese paths use modified UTF-7 over IMAP. Existing Inbox/Sent reads and sending
are unchanged. Empty leaf deletion only; special/configured folders protected.
No recursive deletion, message purge, copy/delete fallback or EXPUNGE.

New scope `email:manage` is explicitly required for all mutation preview/execute/
receipt routes. Production grants it explicitly to the existing shared external-Agent token after smoke validation. Reading retains `email:read`.
Migration 0015 creates only `mail_operations` and its owner index. Operation IDs
are token-owned, frozen, expiring previews and single-use CAS execution keys.
Disconnects after writes yield unknown; crashes can leave executing. Neither is
replayed. Confirmed provider OK is recorded separately from subsequent user-side
source/destination checks. Multiple independent previews are not cross-deduped;
Agents must divide ownership. Read IDs bind account, folder, UIDVALIDITY and UID.

Routes:
- GET /v1/email/folders
- GET /v1/email/folder-messages
- POST /v1/email/folder-operations
- GET /v1/email/folder-operations/{operation_id}
- POST /v1/email/folder-operations/{operation_id}/execute

Skill changes instruct official-email comparison and exact-email web lookup for
proactive creator Key requests, retaining four evidence tiers and mapping to
已验证 / 待确认 / 疑似冒充 folders. No automatic outreach, Key distribution or
suppression based on identity classification.

Rollout: build/publish CLI+Skills together only when backend is upgraded. Before applying 0015, roll the readiness compatibility patch to mail roles at a drained safe boundary: legacy workers hard-code revision 0014 and would refuse restart after migration. The new readiness code accepts both 0014 and additive 0015; the mail-role capability marker remains 0014 because sending schema/protocol is unchanged. Then apply 0015 to the isolated agent DB and switch the API, preserving runtime gates, SMTP/IMAP configs and ongoing jobs. Do not migrate while unpatched production mail roles could need restarting. Explicitly authorize management
scope grants to chosen tokens. Validate with isolated test folders/mail only,
not live Inbox mutations. Existing production IMAP data is not touched by tests.

Limitations: IMAP has no cross-client transaction with our database. Empty-folder
DELETE cannot atomically exclude external arrivals; only delete retired folders
with no routing rules/concurrent writers. The system refuses nonempty folders at
preview and execution. Reads remain bounded; large bodies may be omitted. Moving
unprocessed replies/bounces outside monitored folders can affect ingestion; record
evidence first. Management does not automatically change the monitor's scope.

Validation: 44 targeted backend tests passed (including old/new schema readiness compatibility); full Go suite passed; installer tests 3 passed; fresh local SQLite migration reached 0015. Full backend run: 714 passed, 70 skipped, 14 setup errors because dedicated PostgreSQL/Redis environment variables were absent (not test assertion failures). Release integration checks: Linux PostgreSQL 17 / Redis 7 migration, multi-agent and queue isolation checks passed (34 tests before deployment tooling began); deployment tooling and real backup/restore checks passed separately (43 tests). The legacy resource-budget baseline was excluded because it assumes the older enrichment concurrency. Four-platform CLI and Skill assets built and checksums verified.

Production validation: additive migration reached 0015 with historical email_sends count unchanged. API uses fmg-agent:mail-folders-0816; mail/dispatch/monitor use fmg-agent:mail-compat-0816. Enrichment uses fmg-agent:enrichment-compat-0816, changing only schema-readiness compatibility and preserving its 10 execution slots/configuration. All roles passed readiness. Both mailboxes passed synthetic IMAP create/read/MOVE/rename/empty-delete, replay, permission, attachment/flag preservation and cleanup checks; no SMTP test calls or real-message mutations. Temporary test tokens revoked. Original runtime gates restored; no task-level pause was cleared. Full predeployment database dump validated and retained under /opt/fmg-mail-folders-0816/backup.
