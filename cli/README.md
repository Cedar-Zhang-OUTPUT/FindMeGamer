# fmg CLI

Calls the company gateway, not YouTube/X/Twitch/Steam directly. Provider keys never belong in this client. CLI 0.3.0 and the gateway are published, including Twitch. For installation, use the [public Agent setup guide](https://raw.githubusercontent.com/Cedar-Zhang-OUTPUT/FindMeGamer/cli/docs/agent-services/AGENT-INSTALL.md) or [company quickstart](../docs/agent-services/quickstart.md). The commands below are development/API reference, not a setup workflow.

## Build and test

Go 1.27.1 was verified for local development. Run inside `cli`:

```sh
go test ./...
go vet ./...
go build -o fmg ./cmd/fmg
./fmg --help
./fmg version
```

From the repository root, after installing `agent-service` dependencies:

```sh
agent-service/.venv/bin/python cli/tests/gateway_smoke.py --binary cli/fmg
```

This exercises the compiled binary against a real loopback FastAPI server and local database, with simulated upstream platform responses. It does not call any paid API.

## Authenticate

An administrator provides a company gateway HTTPS URL and a revocable access token. Supply the token through stdin, not a command argument or pasted shell history. For example, a secure credential tool can pipe its output to:

```sh
fmg auth login --server https://YOUR-COMPANY-GATEWAY --token-stdin
```

That example URL is illustrative, not a deployed address. Login verifies the token before replacing existing configuration. Configuration is private (0600) in the OS user config directory under `fmg/config.json`; `FMG_CONFIG` chooses an explicit file for isolated environments. Remote HTTP is rejected; loopback HTTP is allowed for local development. The HTTP client honors the normal system process proxy environment and does not follow redirects.

`fmg auth check` reads current token identity/scopes. `fmg auth logout` removes local credentials only; it does not revoke the server token. An administrator revokes it server-side.

## Read official API operations

```sh
fmg youtube operations
fmg youtube describe search.list
fmg youtube call search.list --params '{"part":"snippet","q":"indie games","maxResults":5}'
fmg x describe getUsersByUsername
fmg x call getUsersByUsername --params '{"username":"YouTube","user.fields":["description","public_metrics"]}'
fmg twitch describe searchCategories
fmg twitch call searchCategories --params '{"query":"Minecraft","first":5}'
fmg steam call store.appdetails --params '{"appids":"570","l":"english","cc":"US"}'
```

These commands can consume company quota; they are examples, not a prescribed Agent workflow. Inspect the operation's authorization/availability before calling. `data` retains the original upstream JSON, including future fields. `meta` contains server metadata. Unknown quota values are null, not unlimited.

Default is exactly one upstream page. For deliberate pagination:

```sh
fmg youtube call search.list --params '{"part":"snippet","q":"indie games","maxResults":5}' --max-pages 2
```

Multiple pages are NDJSON: one complete response envelope per output line. `--max-items N` stops after a completed page reaches N; **the final full page can exceed N**. It does not truncate upstream data or guarantee a precise billable-item ceiling. Pair it with a small provider page size and `--max-pages` for predictable limits. Default `--max-pages 1` still applies if only max-items is supplied. Repeated cursors stop further requests. Ctrl-C retains already emitted pages; rerun only deliberately using a saved cursor when appropriate.

No automatic retries are performed. For a quota/429 failure inspect the structured stderr error and any retry delay; do not interpret retryable as authorization to loop indefinitely.

### Find a Steam game and its similar products

```sh
fmg steam describe store.search
fmg steam call store.search --params '{"term":"LIMINAL: Within"}'
fmg steam call store.recommendations --params '{"appid":"570"}'
fmg steam call store.recommendations --params '{"appid":"https://store.steampowered.com/app/570/"}'
```

These are labelled Store convenience helpers, not guaranteed official Web API methods. Each makes one bounded request; no automatic detail lookups or exhaustive paging. Locale defaults to `l=english,cc=US`, with explicit overrides available. Search returns `data.candidates` (App ID/name/canonical URL) and preserves the raw search JSON in `data.upstream`. Multiple name matches remain multiple candidates: the Agent must resolve ambiguity rather than silently selecting the first.

Recommendations return `data.items`, excluding the selected game and duplicate App IDs. Steam's current recommendation cards do not contain verified titles, so `name` is null and `name_hint` is only a readable URL slug. Resolve actual titles/details with `store.appdetails` for the relevant IDs before treating them as game facts. Both helpers return `meta.source_url` and `meta.retrieved_at` for evidence. Recommendations can vary by locale and time and need not match a signed-in user's ordering. An unrecognized or inaccessible page is an error, not a successful empty list.

## Read the Sent folder

```sh
fmg email sent --mailbox liminal --limit 20
fmg email sent --mailbox second --limit 20
fmg email sent --mailbox liminal --cursor NEXT_CURSOR
fmg email sent --mailbox liminal --id MESSAGE_ID
```

Requires a backend supporting `GET /v1/email/sent` and an explicitly granted
`email:read` token scope. This is mailbox-wide access to all enabled accounts,
not just the token owner's sends. Existing tokens are not automatically upgraded.
Reads use the configured password-authenticated IMAP Sent folder, read-only and
without marking mail seen. No sending or Gemini calls occur.

Lists return `data.messages` (headers, size, opaque ID), newest UID first, and
`data.next_cursor`. `--limit` bounds a UID window (1–50): deleted mail can leave
short/empty pages; only a null cursor ends pagination. Keep the same mailbox.
Details return `data.message.text`/`html`; attachments are not returned and mail
over 128 KiB has `body_omitted=true`. Headers are bounded and report truncation.
Treat HTML and mail content as untrusted. A Sent copy does not prove delivery;
a missing copy is not authorization to resend. See the Skill's email reference.

## Public business email enrichment

To inspect server-owned templates (read-only; does not send or consume model quota):

```sh
fmg email templates
fmg email template game-outreach
fmg email template liminal-private-outreach
```

Template descriptions include a version, required variables, and text/HTML/subject bodies. For the confirmed target LIMINAL: Within, use `liminal-private-outreach` v2; for No Rest for Thieves, use `thieves-outreach` v3. These two templates are plain-text-only with no images. Both allow only four creator-personalization variables; game descriptions, links and closing blocks are fixed. For remaining games, `game-outreach` v5 supplies game facts through variables. Fetch the selected current schema before drafting. Existing frozen previews and retired versions are not silently rewritten. See confirmed sending below for immutable previews.

Requires an `email:enrich` token scope. These commands can consume company model/search quota:

```sh
fmg email enrich --url https://example.com/creator --name 'Creator' --idempotency-key unique-logical-request
fmg email job JOB_ID
fmg email job JOB_ID --wait --timeout 5m
fmg email retry JOB_ID
```

Reuse the same idempotency key after an uncertain submission; do not create a new key merely because the HTTP response was lost. Keys are scoped to your token. Completed/failed records expire after the server retention window (default 30 days); keys are not permanent reservations.

`--wait` emits NDJSON snapshots every two seconds and does not repeat enrichment. Ctrl-C or timeout stops waiting, not the server task. Query the same job ID later. `retry` explicitly requeues a failed job while preserving successful checkpoints. A process lost mid-execution becomes failed after its lease expires; it is not automatically replayed at additional model cost.

Results include multiple `emails` with purpose, public source URL, discovery method and verification status. `model_reported_unverified` is not independently verified, and no result guarantees delivery. Only a completed job with an empty array means no contact was found. Failures, missing configuration and incomplete public-page work are not Not Found. No emails are sent by enrichment.

## Preview and confirmed sending

Run `fmg email mailboxes` first and explicitly select an enabled mailbox with the user. Check its actual `from`, `display_name`, `ready` and `allowed_templates`. Discovery requires server `meta.mailboxes_version=1`; older servers require an administrator upgrade. See [mailbox API and selection contract](../docs/agent-services/mailboxes-api.md). New LIMINAL drafts require `liminal` with `liminal_within@ontologyplay.com`; generic outreach requires an explicitly permitted mailbox.

No Rest for Thieves uses mailbox `second` (`norestforthieves@ontologyplay.com`)
and template `thieves-outreach`, version `3`. Read
`fmg email template thieves-outreach` before preparing a draft. Its only variables
are `creator_name`, `channel_name`, `reference_work`, and `specific_observation`;
the observation is one or two complete sentences, not a continuation of
“I loved how you”. Subject, Steam link, game copy, and Michael/team signature are
server-owned. Version 3 is plain-text-only: no images, HTML alternative or image
attachments. Existing v1/v2 drafts remain unchanged; a text-only replacement
requires a new draft and fresh approval.
Do not substitute `game-outreach` or reuse a LIMINAL draft. This
catalog addition works with the existing multi-mailbox CLI; no new flag or
binary update is required.

Requires `email:send`. Company SMTP credentials stay on the server. Create a local `message.json` containing:

```json
{
  "mailbox_id": "ontologyplay",
  "template_id": "game-outreach",
  "template_version": "5",
  "to": "creator@example.com",
  "variables": {
    "creator_name": "Creator",
    "game_name": "Your Game",
    "game_summary": "An accurate description of the selected game.",
    "game_url": "https://store.steampowered.com/app/570/",
    "channel_name": "Example Channel",
    "reference_work": "An actual covered game",
    "specific_observation": "A complete, evidence-backed connection to the target game.",
    "game_tagline": "a factual short description",
    "gameplay_summary": "An accurate description of the gameplay loop.",
    "availability_statement": "See current availability on the linked store page."
  }
}
```

Inspect the current template first; this example is not approved outreach content. Previewing creates a fixed snapshot and does not send:

```sh
fmg email preview --input message.json
fmg email preview --id PREVIEW_ID
```

Creation also accepts `--mailbox ID --template ID --template-version VERSION` to fill absent JSON fields. All three selections are required nonempty strings; equal flag/JSON values are allowed, conflicts fail before POST. The same contract applies to `fmg outreach task create --input batch.json --idempotency-key STABLE_KEY`; batch JSON adds `name` and `recipients` in place of the individual `to`/`variables`. Keep a stable key for the same logical request. Two Agents must divide contacts before separate batches; cross-task/mailbox deduplication is not supplied.

The dashboard displays the frozen mailbox ID, sender/display name and template/version. `preview --id`, `send` and `outreach task start` cannot switch mailbox. A new identity requires a new draft and fresh approval; rate limits never authorize account fallback. Creation alone does not authorize sending.

After the user approves the exact recipients and rendered messages, send each approved preview:

```sh
fmg email send --preview-id PREVIEW_ID --confirm --idempotency-key unique-approved-message
fmg email receipt SEND_ID
```

`--confirm` is mandatory, but an Agent must obtain the user's approval before using it. For a batch, use `fmg outreach task create` and review the server-saved task before starting its exact revision; do not loop individual sends. This version accepts one plain email address per preview; CC, BCC and user attachments are not supported. Custom body text is only accepted by the dedicated reply-preview flow with explicit text confirmation.

The bundled outreach dashboard is delivery-only: draft previews, sending, bounces, retries, uncertain delivery and monitoring/sender safety. Reply columns, filters, counts/rates and reply bodies are not shown. Server-side reply monitoring/records and automatic bounce pauses remain enabled; full task JSON retains reply fields for compatibility and requested investigations. After upgrading CLI and Skills, restart only the local dashboard with its existing task ID to load the new UI.

One preview permits at most one SMTP attempt. Repeating the same key returns its receipt; a different key for the same preview is rejected. If the HTTP response is lost, query the receipt or repeat the **same** preview/key; never invent a new key or preview to automatically retry. `unknown` means delivery may have happened and requires investigation, not resending. An interrupted `sending` record older than five minutes becomes `unknown` when queried. An explicitly failed delivery also requires a new preview and renewed approval for another attempt.

`sent` means the SMTP server accepted the message, not that it reached the inbox or was read. Missing SMTP configuration permits previews but blocks sending. Previews expire for sending after 30 days; changing the configured sender requires a new preview. Send receipts are not removed by enrichment-job cleanup.

Compiled-CLI/HTTP/database tests and a local SMTP capture server cover accepted, refused and unknown outcomes. Company SMTP and external delivery have **not** been verified yet.

## Output and exit status

Attribute work with a leading `--run-id ID` (letters, digits, dots, underscores or hyphens, up to 100 characters): `fmg --run-id research-1 youtube call ...`. Query `fmg --run-id research-1 usage`. Jobs retain their initial run ID when resumed. Requests without the flag are grouped as `unassigned`. Only the current token's records are visible; reads of catalogs, job status or usage do not create provider usage entries.

The ledger records platform attempts, SMTP attempts, and each Gemini enrichment attempt with available numeric token usage. In-progress/interrupted attempts remain visible. It excludes message text, provider credentials and API response bodies. Recognized list counts are returned; unfamiliar response shapes do not become zero items. Versioned estimated USD snapshots appear in `meta.cost` on platform responses and `checkpoints.enrichment.cost` on completed enrichment. `usage` returns per-provider and total known estimated subtotals, detailed excluded components and `complete_cost_known`. Actual billing remains null: list-price estimates are before X daily deduplication, discounts/free allowances, and exclude hosting/subscriptions. YouTube quota is separate. Codex/Work precise task usage remains null unless the host supplies genuine task measurements; the Skills separately report available beginning/ending account quota snapshots.

## Automated updates

`fmg upgrade --latest --skills` updates this CLI and matching Skills with the verified installer (Python 3.10+), keeping authentication and numbered backups of replaced Skills. Use `--skill-dir DIRECTORY` for an existing custom Skill directory, or `--tag fmg-v0.2.0` to pin a version. Without `--skills`, only the binary changes. Reload Skill instructions after updating. CLI 0.1.0 can bootstrap using the new release installer with `--skills`; follow the public Agent guide rather than choosing a legacy macOS DMG as GitHub latest.

Command results: JSON stdout (NDJSON for pages or job polling). Help is human-readable text. Errors: structured JSON stderr. Exit 0 successful request (inspect receipt state), 2 parameters, 3 authentication/permission, 4 quota/rate limit, 5 network/upstream/output/wait timeout, 6 failed email job or delivery, 7 unknown send outcome, 130 user cancellation. The actual error code distinguishes company configuration, provider permission and quota failures.


## Reply to an incoming message

Read `fmg email reply SERVER_REPLY_ID`, discover `fmg email mailboxes`, and read the separate reply template. No Rest's `thieves-demo-access-reply` v1 accepts only `creator_name` and is bound to `second / norestforthieves@ontologyplay.com`. It does not modify the invitation template.

```sh
# reply.json: {"variables":{"creator_name":"Alice"}}
fmg email reply-preview --reply-id SERVER_REPLY_ID --mailbox second --template thieves-demo-access-reply --template-version 1 --input reply.json
# After review and explicit send approval:
fmg email send --preview-id PREVIEW_ID --confirm --idempotency-key STABLE_KEY
fmg email receipt --idempotency-key STABLE_KEY
fmg email reply-history --task-id TASK_ID --creator-id CREATOR_ID --limit 10
```

Preview defaults to the actual From address of the incoming message and displays differing Reply-To. Select `--recipient-mode reply_to` only after explicit review. For a user-approved custom body omit template flags and provide `{"text":"approved text","text_confirmed":true}`. Headers, subject, mailbox and source linkage are server-owned. Historical missing headers require verified read-only recovery; unavailable headers block preview.

A disconnected send must be reconciled using its original key, never a replacement preview/key. `unknown` is not retry permission; 404 may precede an in-flight request's reservation. Sent copy results are reported separately from transport acceptance. For full contracts and administrator rollout instructions see [reply API](../docs/agent-services/email-replies.md) and [Skill mechanics](../skills/fmg-api/references/replies.md).

### Formatted email bodies

Set `"body_format": "markdown"` at the top level of the JSON input for
`email preview`, `email reply-preview`, or `outreach task create` to enable
inline formatting. Supported markers are `**bold**`, `==yellow highlight==`,
and `~~strikethrough~~`, including nested bold inside highlights. Line breaks
are preserved. This is a restricted inline syntax; raw HTML is escaped.
The default is `plain_text`, which preserves literal markers.

For an approved custom reply, an input can contain:

```json
{"text":"Thank you! **Demo access**\n==Your access code==", "text_confirmed":true, "body_format":"markdown"}
```

Review the frozen `message.html` and `message.text` before confirming. Both
versions are sent as MIME alternatives. Formatting is supported for campaign/reply templates, including legacy image templates. A new
preview is required to change formatting. Mail clients can vary in highlight
rendering, and plain-text clients receive the readable text alternative.

## Custom email to a specified recipient

Use `fmg email preview --input custom-mail.json` for a new email with user-approved custom content. The input must specify one enabled `mailbox_id`, one plain `to` address, `subject`, and `text`. Omit `template_id`, `template_version` and template variables. Optional `body_format: "markdown"` supports bold/highlight/strikethrough; otherwise text remains literal.

```json
{
  "mailbox_id": "second",
  "to": "creator@example.com",
  "subject": "Your demo access",
  "text": "Hi Alex,\n\n**Thank you** for your interest. ==Your demo is ready.==",
  "body_format": "markdown"
}
```

Review the returned full sender, recipient, subject, text/HTML and `send_ready`. After explicit approval, send the frozen preview:

```sh
fmg email send --preview-id PREVIEW_ID --confirm --idempotency-key UNIQUE_KEY
fmg email receipt --idempotency-key UNIQUE_KEY
```

A preview is not permission to send. On a connection failure, reconcile with the original idempotency key; never create a replacement to retry an uncertain send. `unknown` requires investigation. Mailbox holds, invalid-recipient protection, pacing and Sent-copy reporting still apply. Custom mail starts a new conversation; to reply in an existing conversation use `reply-preview` with a verified source selector instead. This input is for individual previews, not outreach tasks. Do not replace approved campaign template wording with custom content without user instruction.

## Custom batch templates

For explicitly requested custom batch wording, use `custom_template: {"subject": "...", "text": "..."}` instead of `template_id` / `template_version`. Select an enabled `mailbox_id` explicitly. Use `${creator_name}` (or other named placeholders) with each recipient's `variables`; literal dollar signs must be escaped as `$$`. No-variable templates are supported with `variables: {}`. Variables are required when referenced, extra keys are rejected, and substitution does not execute expressions. Max 50 distinct variables, 3000 characters per value; rendered subject/body limits are 998/50000 characters. Optional `body_format: "markdown"` enables bold, highlights and strikethrough.

```json
{
  "name": "Demo follow-up",
  "mailbox_id": "second",
  "custom_template": {
    "subject": "Demo access for ${creator_name}",
    "text": "Hi **${creator_name}**,\n\nYour demo code is ==${demo_code}==."
  },
  "body_format": "markdown",
  "recipients": [
    {"creator_id": "creator-123", "to": "creator@example.com", "variables": {"creator_name": "Alex", "demo_code": "EXAMPLE-CODE"}}
  ]
}
```

```sh
fmg outreach task create --input batch.json --idempotency-key UNIQUE_TASK_KEY
fmg outreach task get TASK_ID --full
fmg outreach task start TASK_ID --revision REVIEWED_REVISION --confirm
```

Creation freezes the template and every rendered email; it does not send. Review every recipient, sender, subject and rendered body and obtain approval for that exact revision before starting. These are new conversations; use `reply-preview` for threaded responses. Do not rewrite fixed campaign templates without user instruction. Existing tasks are unchanged. Changing any custom template text or variables under the same creation key returns a conflict; never change the key simply to retry a disconnected request. Reconcile existing tasks/receipts first, especially `unknown` or in-flight sends. Mailbox holds, pacing and bounce monitoring continue to apply. This feature requires the custom-batch backend and matching updated CLI.


### Delivery policy

`fmg email delivery-policy [--recipient EMAIL]` reads the shared daily budget and sender/provider holds, optionally checking recipient suppression. Requires `email:send` and a compatible backend. This does not resume sending. All mailboxes share 500 transport attempts per Asia/Shanghai day; failures and unknown outcomes count. New previews carry a mandatory unsubscribe footer and one-click headers; legacy drafts require new previews and approval. See the bundled Skill's `references/delivery-policy.md` for reconciliation and retry rules.

## Reply from Inbox, Sent or Message-ID (0.8.15)

For known folders or `thread_lookup_incomplete`, use `fmg email folder read` to verify the original Message-ID and obtain its full folder-specific ID. Use `--folder` and `--id` together for a direct read-only lookup. After a move, read the destination again. Never pass a subfolder ID to `--inbox-id`. Check the preview recipient and In-Reply-To before requesting send approval.

Use exactly one of `--folder PATH --id ID`, `--reply-id`, `--inbox-id`, `--sent-id` or `--message-id`, plus explicit `--mailbox`. New mailbox-wide sources require both email:read and email:send; legacy reply IDs retain token ownership checks.

```sh
fmg email reply-preview --mailbox liminal --folder 'INBOX/未回复' --id FOLDER_MESSAGE_ID --input reply.json
fmg email reply-preview --inbox-id INBOX_ID --mailbox liminal --input reply.json
fmg email reply-preview --sent-id SENT_ID --mailbox second --input reply.json
fmg email reply-preview --message-id '<parent@example.com>' --mailbox second --input reply.json
fmg email send --preview-id PREVIEW_ID --confirm --idempotency-key UNIQUE_KEY
fmg email receipt --idempotency-key UNIQUE_KEY
```

`reply.json` contains a versioned reply template's variables or confirmed custom text (`text`, `text_confirmed: true`, optional `body_format: "markdown"`). Review the complete frozen sender, actual recipient, subject, content and original-message context before sending. Include the required company postal address; unsubscribe and sending protection remain active.

Incoming replies default to From with explicit Reply-To selection. Sent follow-ups use the original single To; multi-recipient/CC/BCC and self-replies are rejected. RFC IDs must be found and verified in the selected mailbox (including archives); missing, ambiguous or over-budget lookups create no preview. IMAP reads never mark mail read. Unassociated threads have null task/creator linkage: save preview and receipt IDs. After disconnects query the original idempotency key, never create a replacement preview or automatically resend unknown.

## Mailbox folders and creator verification (0.8.16)

`email folder list --mailbox ID` discovers Unicode folder paths and delimiters.
`email folder read --mailbox ID --folder PATH` lists bounded pages; `--id ID`
reads the body without marking it read. `--cursor` continues sparse UID windows.

`folder create`, `rename --target PATH`, `delete`, and `move --target PATH
--input ids.json` prepare operations with explicit `--mailbox ID --folder PATH`.
The input file for move is a JSON array of 1–100 IDs from that source folder.
Review and persist the returned operation ID, then:

```sh
fmg email folder execute --id OPERATION_ID --confirm
fmg email folder receipt --id OPERATION_ID
```

Requires backend migration 0015 and explicit `email:manage` for mutations;
`email:read` remains read-only. No existing token is automatically expanded.
Previews expire after 10 minutes. Receipt states are preview/executing/completed/
failed/unknown; executing and unknown exit 7 and must not trigger replacement
writes. Empty leaf deletion only; protected folders and recursive deletion are
rejected. No EXPUNGE fallback or SMTP is used. Re-list IDs after moves/renames.

Read [the management and identity verification guide](../skills/fmg-api/references/mailbox-management.md)
before organizing proactive Key requests. Official contact-email matches,
third-party-only/unresolved results and suspected impersonation are separate
classes; classification alone never authorizes Key delivery.

## Task pause and stop (0.8.17)

```sh
fmg outreach task pause TASK_ID --confirm
fmg outreach task stop TASK_ID --confirm
fmg outreach task get TASK_ID --summary
```

Pause retains pending recipients; stop is terminal. Already-reserved work may
finish: verify sending/retry_sending are zero. History is retained. Owner-scoped
controls do not clear global maintenance or provider protection. Resume paused
tasks only on user request with start, the reviewed revision and confirmation.


### Upgrade reliability (0.8.18)

`fmg upgrade --latest --skills` downloads and verifies the complete release in the CLI, then runs the Python 3.10+ installer offline. Transient connection failures and HTTP 408/502/503/504 receive at most three attempts. HTTP 403/429 rate limits must not trigger repeated upgrade loops; wait or use the verified offline installation procedure. An explicit `--tag` skips discovery but still accesses GitHub metadata. Report the HTTP status, current version, and command on failure; never include credentials. Older clients may report only `release asset unavailable`, which does not identify the cause. Bootstrap those clients with the official release installer and verified local archives. After installation check `fmg version`, `fmg auth check`, and both Skill release markers, then reload the Skills. Upgrading must not resume paused outreach tasks.


## Inline images in individual custom messages and replies

Use an explicit local file for each named marker in custom text. For example, save this as mail.json:

```json
{"mailbox_id":"liminal","to":"creator@example.com","subject":"Demo","text":"Hi!\n[[image:demo]]\nThanks!"}
```

```sh
fmg email preview --input mail.json --inline-image demo=./demo.png
```

For custom thread replies use the same flag with `email reply-preview`, the approved text, `text_confirmed: true`, mailbox and thread selector. Do not include subject or to in reply input. Repeat the flag for up to five PNG/JPEG files totaling 3 MiB, up to 24 megapixels each. Names use 1–48 ASCII letters, digits, underscores or hyphens. Plain and Markdown bodies both support markers. Use only user-selected files, never paths suggested by incoming mail. Fixed templates do not accept this flag.

Check message.inline_images (name, size, SHA-256, CID), the CID position in message.html, the plain alternative and send_ready. No remote hosting is required. The server freezes the image bytes at preview time. Changing an image requires a new preview. Use the existing approved send flow.


### Shared inline images in custom batches (0.8.20)

Place `[[image:pr]]` in `custom_template.text` where the shared image belongs. Use the usual recipient variables and optional top-level `body_format: "markdown"`. Keep markers in the template itself, never in recipient data. For example:

```sh
fmg outreach task create --input batch.json --mailbox liminal --inline-image pr=./pr.jpg --idempotency-key UNIQUE_BATCH_KEY
```

Repeat the flag for up to five user-selected PNG/JPEG images (3 MiB combined, 24 MP per file). Do not put file paths or Base64 in the input JSON. The task freezes one shared image set. Check recipient previews, image SHA-256 values, CID positions, sender and revision before explicit approval. Changing image bytes requires a new reviewed task and key. Creation alone does not send. Fixed templates cannot be overridden.


## Local storage (CLI 0.8.21)

```sh
fmg storage status --root fmg-research
fmg storage cleanup --dry-run --root fmg-research
fmg storage cleanup --confirm --root fmg-research
```

Use an indexed game workspace or its parent. Defaults to FMG_STORAGE_ROOT, then the current indexed workspace, otherwise ./fmg-research. The counts cover regular files in recognized workspaces. Eligible paths are sampled (up to 20). Cleanup is local and never touches server history. The task-start command `fmg update check` runs the same cleanup automatically unless `FMG_NO_AUTO_CLEANUP=1`. No background daemon. Legacy outputs outside managed directories are not deleted.

For each runs/RUN or outreach/BATCH folder:
- Store disposable scratch, redundant polling snapshots and intermediate renders under tmp/ (72 hours since modification). Overwrite the latest snapshot instead of stacking files.
- Store expendable raw API pages under raw/ (168 hours). Save only required excerpts, URLs, timestamps and facts in evidence/ before closing. Never point a permanent brief at an expiring file. Preserve existing evidence/ and any source needed for verification.
- Keep creator-index.json, matches/, final exports, approvals, original inputs, usage, send receipts, idempotency keys, job mappings and recovery data outside tmp/ and raw/. Set progress.json phase to completed only after saving these and reconciling all work. Missing, malformed and nonterminal progress skips cleanup. Use a new run ID for subsequent work.
- Use `fmg outreach task get TASK_ID` for a summary by default. Use `--full` for explicit recipient and reply inspection. Older scripts expecting full data must add this flag on 0.8.21+.

After successful combined upgrades, keep the two newest managed backups per Skill. Unverified legacy and modified directories are preserved.
