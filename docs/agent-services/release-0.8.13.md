# 0.8.13 — delivery protections and unsubscribe

Status: implemented, independently reviewed and deployed on 2026-12-02. CLI/Skill package built and install-tested. Mailbox/provider holds are preserved; deployment does not resume bulk sending.

## Behavior

- One durable service-wide budget of 500 transport attempts per Asia/Shanghai calendar day. Every mailbox, individual/batch/reply/retry uses the same atomic reservation. Failed/unknown attempts count; idempotent replay does not. Migration backfills historical attempts, excluding explicitly recorded no-transport results.
- SMTP535 including OAuth-disabled SMTP AUTH immediately holds that sender; clear Gmail421-4.7.28 evidence holds the affected recipient domain and Gmail/Googlemail group across senders. Ordinary recipient policy refusals alone do not imply sender-wide spam blocking.
- Confirmed nonexistent recipients and unsubscribe requests create durable address-wide suppression across mailboxes. DSN recipient identity must uniquely match the original frozen recipient; ambiguous/forwarded/missing identities remain read-only notices. Migration does not treat unverified legacy diagnostics as global exclusion evidence.
- Only explicit terminal transient DSNs can schedule bounded retries (15 minutes, 1 hour, 6 hours; maximum three). Delayed provider-queued messages and unknown submissions never authorize automatic resends. Every retry retains root task authorization/hold checks and the same frozen content.
- Every newly generated fixed/custom/batch/reply draft contains visible text/HTML unsubscribe footer and List-Unsubscribe/List-Unsubscribe-Post headers. Ordinary GET displays confirmation without mutation. Bounded confirmation/form and multipart one-click POSTs are unauthenticated, idempotent and share global suppression. Public DB operations run off the ASGI loop.
- Legacy approved snapshots are not rewritten: sending requires a freshly approved compliant draft. Historical receipts remain readable.
- `fmg email delivery-policy [--recipient EMAIL]` reports shared quota and protections without clearing them. Both Skills explain the shared ceiling, recipient exclusions, reapproval, safe waiting and no bypass/resend rules.

## Validation evidence

Base `be5df64`; main implementation `a73842f`; independent behavioral tests `0c6bd80`; review fixes `4a7262d` and `e714b3a`; additional integration fixture/test updates `4627d1d` and `b4bc06f`.

- Go `test ./...` and `vet ./...`: passed.
- Cross-built CLI for macOS/Linux arm64/amd64 plus Skill archive; actual installer/upgrade/archive tests: 4 passed. Candidate tag used locally: `fmg-v0.8.13`; nothing uploaded.
- Backend suite with isolated PostgreSQL/Redis and compiled CLI, excluding Linux-prefork integration files: 738 passed, 1 skipped, 2 outdated-fixture failures. The two failures were missing recipient evidence in a synthetic bounce and missing mandatory unsubscribe URL in a local test configuration. Both corrected and rerun successfully.
- Final targeted verification of those fixtures, monitor leadership, multipart unsubscribe and all review regressions: 32 passed. Affected real PostgreSQL suite: 209 passed. Real cross-mailbox last-slot contention: passed. Actual CLI → HTTP → PostgreSQL/Redis → restarted solo worker → local fake SMTP: passed.
- Independent final source review: all four findings addressed. Findings covered SMTP535 propagation, DSN recipient matching, false-positive sender holds and public endpoint blocking; the residual echoed-address spam false positive was fixed and re-reviewed.
- No real emails, paid Gemini calls, production connections or provider changes were made for implementation/testing.

## Linux rollout rehearsal — 2026-12-02

13 isolated Linux Docker tests passed: release-image migrations, real role readiness, actual CLI smoke, database dump/restore, two-Agent isolation/idempotency, queue isolation, worker-loss unknown handling, expired messages, and shared pacing across direct/batch/retry sends. A separate long-running host resource benchmark was not run; it assumes native database PIDs rather than container PIDs. The rehearsal used dedicated PostgreSQL/Redis, virtual SMTP/Gemini and CPU/memory limits; no real mail or paid calls. Test harness fixes added curl, allowed CPU-capped prefork startup time, and replaced obsolete spam/30-second retry expectations with verified terminal-transient/15-minute scheduling.

CLI bundle/installer verification rerun: 4 passed. Go tests rerun: passed.

## Previous local limitation (resolved by Linux rehearsal)

The Docker daemon was unavailable. Existing Celery prefork integration tests on macOS failed with the fixture/runtime error `ValueError: not enough values to unpack (expected 3, got 0)` in Celery's trace initialization. `test_multi_agent_mailboxes.py` and `test_queue_isolation_integration.py` therefore require an isolated Linux run; the release-container restore test was skipped. Do not describe those tests as passed. Application/database concurrency has separate passing PostgreSQL coverage above.

Follow [the rollout checklist](mail-protection-rollout.md): use a reachable stable HTTPS unsubscribe base, verify proxy POST/GET and logging behavior, validate signed List-Unsubscribe headers in an authorized delivered message, preserve subscription suspension/admin holds, and reconcile pending legacy drafts. Backend capability alone does not guarantee a client's unsubscribe button or inbox placement. Existing8/9/10-second pacing remains in force.

Design rulings: the500 limit is shared, not per mailbox (lower aggregate throughput); crash reservations conservatively count (potentially fewer successful sends); ambiguous historical DSNs do not globally suppress (some old invalid addresses need manual verification); provider grouping uses explicit diagnostic evidence and recipient domains, not DNS MX inference (coverage is intentionally conservative); old approved drafts require new approval (extra review before resuming). None authorizes production resumption or changes provider permission requirements.

## Production verification — 2026-12-02

- Additive migration `0014_delivery_policy` applied after warm-draining API, both mail workers, dispatcher and monitor. Enrichment worker retained its original running container.
- Full database dump created and archive catalog validated; isolated dump/restore test passed. Historical 39,571 receipt rows retain the same whole-row digest (39,334 sent, 234 failed, 3 unknown). Existing sender hold reasons and timestamps match exactly.
- API health and both mailbox worker/monitor role checks passed.
- Public `https://ontologyplay.com/v1/email/unsubscribe/...`: verified read-only GET, idempotent confirmation and one-click POST, bounded input, and non-disclosing unknown-token responses. Only an RFC-reserved example address was used; synthetic test rows were removed, with no email sent.
- Actual CLI 0.8.13 against production reports a shared Beijing-date budget of 500, used 0, remaining 500 on December 2, and both existing SMTP authentication holds. Temporary verification access token revoked.
- Redundant November 29 backup removed after revalidating the retained December 1 backup SHA-256; November 30 and rollout backup retained. No unrelated backups or service credentials changed.
- Provider DKIM coverage and actual mail-client one-click display have not been delivery-tested: no real email or paid Gemini calls were made.
