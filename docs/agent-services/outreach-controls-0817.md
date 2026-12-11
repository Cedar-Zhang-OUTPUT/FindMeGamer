# Outreach task controls — 0.8.17

Adds authenticated owner-scoped POST pause/stop routes, requiring email:send and
confirm=true. CLI exposes task pause/stop TASK_ID --confirm. Responses include
summary counts and in-flight transport/retry counts. Existing receipts and
pending recipients are retained; stop is terminal, pause can be explicitly
resumed using the reviewed revision and existing start validation.

Control and start serialize on the task row against transport reservation.
Start acquires the delivery-policy lock first, matching transport lock ordering.
Already-reserved transports may finish; callers must poll summary to drain.
Workers already enforce task state at reservation and retry eligibility, so
only the API requires replacement. There is no queue purge, migration, global
control grant, automatic resume or protection override.

Validation: 61 backend sending/retry/policy/outreach tests passed, followed by
4 control tests including an additional unknown-receipt and sender-hold resume
regression. Full Go suite passed. Four-platform CLI and Skill archive checksums
verified. Production synthetic task checks use no recipients and no SMTP calls.

Deployment 2026-12-11: API image fmg-agent:send-control-0817 replaces
fmg-agent:mail-folders-0816; previous image/config retained for rollback. No
worker/monitor/dispatch replacement or database migration. Global runtime stays
false/false at the user's request. The unfinished active task
be4491bf-99da-4841-9e9c-3a9063507477 is paused, no in-flight sends. Historical
completed tasks retain their previous stored state and computed completion.
