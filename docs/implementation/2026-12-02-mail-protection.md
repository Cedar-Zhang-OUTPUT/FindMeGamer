# Mail delivery protection and unsubscribe

User approved direct implementation on 2026-12-02; no additional design approval. User subsequently authorized isolated rehearsal and production deployment; this does not authorize sending resumption.

1. Backend: additive durable schema for global daily budget, suppression, provider holds and unsubscribe tokens/audit. Atomic final send boundary across mailboxes; Beijing day; cap500 attempts; retries count; no refund after reservation (crash conservatively counted). Existing idempotency kept.
2. Protect: auth535 pauses sender; explicit provider throttling pauses destination provider across senders. Confirmed nonexistent address globally suppressed. Terminal transient failures only capped backoff retries. Delayed provider queue mail and unknown never resubmitted.
3. Unsubscribe: every new draft freezes visible plain/HTML footer and one-click headers; public HTTPS opaque token; GET read-only confirmation, bounded POST mutates. Old previews fail closed for reapproval. Suppression applies to all sends as requested, including replies. In-flight externally accepted mail cannot be recalled.
4. CLI/Skills: read-only delivery-policy command, optional recipient check, safe waiting vs admin holds, immutable preview reapproval and no bypass instructions.
5. Verification: backend regression and concurrency/transactions, CLI tests/vet, standalone migration/rehearsal where available. Fresh independent whole-branch review, fix findings. No real email or paid upstream calls.

Rulings: use service-wide500 budget to cover both ontologyplay mailboxes; count reservations conservatively for crash safety. Cap is not a promise of recipient acceptance. Deployment must configure reachable HTTPS unsubscribe base and retain existing holds. Public POST must not log secret tokens/email or depend on browser cookies. Old templates remain readable, but cannot send without compliant newly approved footer.

Ledger: implementation, CLI/Skills, migration and independent review completed. See ../agent-services/release-0.8.13.md for commits, passing checks, the passing isolated Linux rehearsal and production verification. Existing sender holds remain; no sending resumption.
