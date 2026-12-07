# Thread Reply Implementation Plan
> Execute inline using superpowers:executing-plans; user already authorized development and publication.
**Goal:** Reply from Inbox ID, Sent ID or RFC Message-ID using existing confirmed send workflow.
**Architecture:** Normalize verified mailbox mail into existing reply context, keeping legacy reply ID behavior. Extend bounded IMAP reader for exact-ID lookup; no schema changes.
**Tech Stack:** Python/FastAPI/SQLAlchemy, Go CLI, IMAP.
**Spec:** docs/superpowers/specs/2026-12-07-thread-reply-design.md
## Global Constraints
No real send tests. No worker restart. Preserve authentication, quota, suppression, unsubscribe, idempotency and immutable history. Only read+send tokens can use mailbox-wide replies.
## Review Focus
Wrong-mailbox and stale UID; multi-address ambiguity; forged/duplicate MID; automatic DSN; cross-token campaign context.
## Task 1 — API/source resolver
- Write failing tests in tests/test_thread_reply_sources.py for scope, selectors, incoming/outgoing recipient, exact search and ambiguity.
- Implement source resolver in email/thread_sources.py, extend email/folders.py, email/replies.py and email/routes.py.
- Run source tests plus existing reply/inbox/sent/policy tests. Commit once green.
## Task 2 — CLI and Skills
- Add CLI tests for three flags and conflict rejection in cli/internal/email_reply_test.go.
- Add --inbox-id/--sent-id/--message-id to reply-preview and document permissions, selection, preview review and failure handling in CLI/Skills.
- Run Go suite, Python installer/bundle tests. Commit.
## Task 3 — Verify and release
- Fresh whole-branch review, fix material issues, build four binaries and Skills.
- Inspect production version/config and worker health. Build image; only switch API safely after draining transport. Preserve runtime flags and queue tasks.
- Read-only production smoke for all sources, no SMTP calls. Publish verified assets and tell user upgrade command.
