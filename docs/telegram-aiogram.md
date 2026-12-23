# Telegram transport migration and rollout

## Architecture

```mermaid
flowchart LR
    Telegram -->|HTTPS update| Flask
    Flask -->|authenticate, validate, commit before HTTP 200| DB[(Database: inbox, digest events, delivery parts)]
    DB --> Worker["Existing result-analysis worker"]
    Worker -->|inbox| Router["Aiogram dispatcher and router"]
    Router -->|parsed event and command| Handlers["Flask workflow handlers"]
    Handlers --> DB
    Flask --> Admission["Shared rate reservations"]
    Worker --> Admission
    Admission -->|one event loop per process| Client["Aiogram Bot and HTTP session"]
    Client -->|Bot API and file streaming| Telegram
```

Previously each synchronous call built its own HTTP request, and the Flask route
parsed commands by splitting raw update dictionaries. Now Aiogram validates
incoming updates, routes supported event types, and supplies parsed commands.
The existing Flask workflow handlers run in the worker after webhook intake.
Three general inbox lanes and one callback-only lane share a per-chat ordering
rule. A slow document read does not block another chat's callback, but it can
delay later updates in the same chat, including other topics. Workflow responses,
announcements, interaction maintenance, and analysis each poll independently.
The Aiogram event loop does not run Flask or SQLAlchemy work.

The transport initializes lazily after fork, keeps a bounded client cache, and
reuses one HTTP session per process. Bot clients are keyed by token so a saved
credential change uses a different client. We retained WSGI instead of adding
an ASGI application or a second worker, and used application database locks
instead of introducing a broker. File-backed SQLite uses a sibling
`.telegram-rate` database because a separate SQLite connection cannot reserve
capacity while the workflow holds a write lock in the primary database.

## Operations and failure behavior

| Class | Migrated operations |
|---|---|
| Send | `sendMessage`, `sendPhoto`, `sendAnimation` |
| Menus and moderation | `editMessageText`, `editEphemeralMessageText`, `deleteMessage`, `deleteEphemeralMessage`, `pinChatMessage`, `answerCallbackQuery` |
| Identity and permission checks | `getMe`, `getChat`, `getChatMember`, `getChatAdministrators` |
| Files | `getFile` and Aiogram file streaming, with both metadata and stream limits |
| Bot management | `getWebhookInfo`, `setWebhook`, `deleteWebhook`, `setMyCommands` |

Aiogram 3.34 supports ephemeral parameters, reply references, and the edit and
delete methods natively. No alternate Bot API HTTP client is used. Telegram Bot
API file downloads are limited to 20 MiB or the lower workflow limit.

- By default new messages are admitted at 20 per second per bot, 1 per second per
  numeric private chat, and 15 per minute per group or channel, shared by all topics for
  the same canonical numeric chat ID. Public aliases resolve through `getChat`
  and are pinned and rechecked; a reassigned alias must be reviewed rather than
  silently followed. Prefer numeric IDs in configuration. Confirmed group
  migrations update stored destinations and chat allowlists. Operations tied
  to an old message ID are never forwarded to the new chat.
- Edits/deletes, callback acknowledgments, and other calls have separate
  budgets. An API `retry_after` pauses all classes for that bot in the shared
  database. Pending synchronous calls wait a bounded time for local capacity;
  they do not wait through a Telegram-imposed pause.
- Invalid credentials suspend that credential fingerprint until a successful
  `getMe` check or token replacement. Rotating a token for the same bot does
  not reset its shared rate budget. Blocked, removed, and unavailable
  destinations do not reactivate on a timer. Authenticated `my_chat_member`
  updates track bot membership and permission changes; a legitimate private
  conversation reauthorizes that user's private destination. Unblocking alone
  does not authorize B/S/T reminders or notices. Linked application
  notifications require an active account with matching Telegram IDs and private
  interaction with the current bot. Until that interaction is recorded, the
  notification sender uses its email fallback.
- Timeouts, broken connections and server errors can leave an uncertain
  delivery outcome. Message creation is not automatically retried in that case.
  An unchanged malformed request is not retried. A confirmed missing deletion
  or unchanged edit completes without another API request. Password reset links
  are not queued by the Telegram response worker.

### Inbox, response queue, and announcement outbox

- The webhook returns HTTP 200 only after a supported update is durably queued
  or already recorded. At capacity (1,000 active updates or 32 MiB of encrypted
  data), or if the enqueue transaction fails, it returns HTTP 503 with
  `Retry-After`. The inbox deduplicates by bot ID and update ID; for the first
  24 hours it also checks the previous deployment-wide replay ledger. It
  preserves receipt order within a chat and prioritizes callbacks across chats.
  Validated updates retain Bot API field names and explicit values (including
  `false`); aiogram's internal defaults, such as omitted link-preview flags,
  are not stored or passed to the workflow handlers.
- The worker can recover a job interrupted before it starts processing.
  Once processing starts, an interruption might have produced side effects.
  After the 10-minute lease, the worker marks it `uncertain` rather than replaying
  it. The same rule applies to announcement and response sends. A known
  temporary read-only file failure can safely defer the inbox update before
  moderation or COA submission. Pending inbox and announcement jobs expire after
  24 hours. Terminal jobs discard their payloads and keep outcome metadata for
  seven days (for an announcement, after the last part finishes). Drain the
  inbox before rotating the Flask secret, or keep the previous key in Flask's
  `SECRET_KEY_FALLBACKS` until the inbox and response queue drain.
- A processed inbox update does not imply successful delivery. The encrypted
  response queue defers known-safe sends and serializes callback-driven edits
  within a chat. It records the confirmed message ID before tracking ownership
  of menus, approval prompts, moderation reminders, or COA review messages.
  Routine response work expires after 15 minutes; callback answers have a
  much shorter window and may expire before Telegram accepts them. Cleanup
  owners retain deletion progress and honor Telegram's retry period without
  spending attempts during the pause. B/S/T notices similarly distinguish a
  pause, a permanent rejection, and an interrupted send.
- Status changes and new-test announcements are queued in the same transaction
  as the change. Status digests flush when a second compatible event arrives,
  a test closes, or the configured window ends, including a one-event window.
  Telegram, Discord, and Root have independent part records. Telegram rate
  limits and explicit provider 429s defer only the affected part. A confirmed
  part is never replayed to repair a different part. A changed destination
  suppresses old jobs rather than forwarding them to a new channel.
- Telegram parts keep each numeric mention link or `@username` intact and
  stay within a conservative 4,096 UTF-16-unit and 80-entity budget. The worker
  resolves current approved participation when planning a digest, prefers
  usernames over numeric IDs, and batches action buttons into valid keyboards.
  Oversized custom formatting may fall back to plain text or the default
  participant label; the participant tokens are kept. Eligibility and message
  content are not re-rendered between parts.
- Inspect `telegram_inbox` and `telegram_deliveries` for `state`, `attempts`, and
  `error`. Root `delivered` means the part was handed atomically to the Root
  outbox, not posted by the bridge. The digest's old `sent_at` value now
  summarizes confirmed completion; diagnose individual failures from the part
  records. Pre-upgrade digest rows are not replayed because their provider
  outcomes cannot be inferred. Investigate `uncertain` jobs before any manual
  resend; the provider might already have accepted them.

## Upgrade and rollback

1. Use Python 3.11–3.15. Install requirements and back up the primary database
   and the SQLite `.telegram-rate` sidecar, if present.
2. With the web and worker processes stopped, run
   `python -m flask --app app:create_app db upgrade`. For file-backed SQLite,
   verify that both processes see and can write the same volume. Deployments
   must use one bot with one shared database. Preserve the SQLite sidecar across
   upgrades; it also holds authorization and suppression state.
3. Start the web and one `run-worker` process using the `Procfile` commands.
   Stop legacy worker processes before activating this topology. Configure the HTTPS Service Base URL for all
   notification links, including account resets and worker-generated messages.
   A managed public URL takes precedence. Without either configured base,
   interactive workflows that allow a fallback use the current request host;
   account reset links require a configured HTTPS base.
4. **Re-register the webhook from Telegram Config after upgrading.** Registration
   establishes webhook ownership and subscribes to membership updates. Only
   `message`, `channel_post`, `edited_message`, `edited_channel_post`, and
   `callback_query`, plus `my_chat_member`, are subscribed. Keep the WSGI origin behind the trusted
   proxy, which must overwrite forwarded headers, before enabling a CIDR allowlist.
5. On a test bot, verify account linking, a public results menu, a permitted
   B/S/T action, COA intake and cleanup, and a status announcement. Do not use
   production credentials for automated tests.

The shared worker runs separate Telegram inbox, callback, response, broadcast,
and maintenance loops. Discord owns its bot session and polls only Discord
delivery rows; Telegram and Root broadcasts progress separately. The Discord
gateway lease coordinates workers using the same tenant database, not bots
shared across independent deployments. Keep one bot per tenant. Do not replay
uncertain work during rollback; review the destination first.

**Suspend Telegram outbound activity** is the new Telegram Config switch. It
blocks new API calls after workers read the committed setting; already admitted
or in-flight requests may finish. Clear it to resume. Inbound webhook processing
and other notification providers remain enabled. The old retort settings no
longer have any effect; historical tables and data are retained. The
custom-command rate-limit warning template no longer applies to Telegram;
Discord's response is unchanged. Replace `{{ new_password }}` with
`{{ reset_link }}` in reset templates; templates without the link get a safe
default message.
Administrators can lower the bot-wide send rate (1–20 per second) and the
group/channel rate (1–15 per minute). Lower settings can exceed the
synchronous wait budget and require workflow-level deferral or retry.

### Operating and troubleshooting

- In **Telegram Config → Telegram Health**, check the inbox/response depths
  and ages, worker heartbeats, and active provider pause before retrying an
  action. **Check live webhook status** validates credentials and compares the
  registered webhook to this installation without displaying the remote URL.
  A stale heartbeat means the poller has not completed a recent tick.
- For a blocked private destination, the user must unblock the bot and
  legitimately interact in its private chat. For a missing group permission,
  restore the bot's role/permissions so Telegram sends a membership update.
  Reissue an operation that already ended permanently only after checking that
  the original operation did not succeed. For invalid credentials, correct
  the token, check live status, and re-register if the bot or URL changed.
- Health counters are hourly aggregates retained for about seven days. API
  counters count operations, not unique recipients; blocked and permission
  counts describe stored admission state. Latency is the mean of accepted
  webhook receipts and confirmed callback answers. There are no message bodies,
  tokens, webhook ownership markers, or recipient IDs in the health metrics.
- Stop old workers before switching a bot to another database. The webhook
  ownership check fails closed for installations with a missing or mismatched
  ownership marker and caches the result for five seconds. It is not a
  distributed lock and cannot fence legacy workers or independently restored
  copies with identical markers. After a restore or failover, stop the old
  deployment before re-registering the intended owner. Use a separate bot for
  staging.

If rollback is needed, stop intake and drain or account for pending jobs before
stopping the new worker. The additive tables can remain in place when restoring
the previous application and requirements, but re-register its webhook and
account for outstanding `response` jobs before rolling back. Downgrading below
`57b51ec9bd31` drops the queues. Do not downgrade into a version that sends generated passwords or AI
retorts without accounting for those security and privacy regressions. Reset
links issued by this version require this version's completion endpoint.

## Behavior and compliance traceability

Use Telegram Configuration to compare recent webhook intake with inbox heartbeats
and outbound outcomes. A re-registration warning means this database cannot verify
ownership; do not register over another deployment's webhook. The authorized
status check still works during outbound suspension. In Bot Integrations, the
worker heartbeat is independent of provider availability; stale data is not a
health signal. See the [scheduler inventory](../README.md#scheduler-ownership)
for worker, CLI, and external task ownership.

| Requirement | Safeguard and location | Automated evidence | Operational dependency or limitation |
|---|---|---|---|
| Bot API methods and file limits | `app/telegram_client.py` uses typed methods and bounded streaming | `test_telegram_aiogram.py`, `test_notifications.py` | No live Telegram traffic was used for development |
| Flood control and group topics | `app/telegram_limits.py` reserves per-bot and canonical-chat capacity and persists shared pauses | `test_telegram_aiogram.py`, `test_telegram_queues.py`, `test_bst.py` | Workers must share rate storage and have synchronized clocks |
| Webhook secret and replay defense | `app/routes.py` verifies the secret and caps the body at 1 MiB; `app/telegram_queue.py` records the encrypted update before acknowledgment | `test_security.py`, `test_telegram_aiogram.py`, `test_telegram_queues.py` | Keep the worker running and the current and fallback secrets available |
| Private message eligibility | `app/notifications.py` checks linked-account identity; `app/telegram_limits.py` persists suppression and authenticated private interaction | `test_telegram_aiogram.py`, `test_notifications.py`, `test_bst.py` | Notification preferences still apply; users must reopen the bot after a block |
| Credentials and chat privacy | `app/telegram_client.py` returns safe error categories; `app/password_reset.py` binds the link to current account state | `test_telegram_aiogram.py`, `test_notifications.py` | Review historic debug logs, proxy configuration, and provider retention |
| B/S/T, COA, public results, and group mentions | Existing workflows run from the inbox; B/S/T uses database reservations to enforce cooldowns across topic changes; digests use independently tracked batches | `test_bst.py`, `test_telegram_interactions.py`, `test_telegram_review_cleanup.py`, `test_notifications.py`, `test_telegram_queues.py` | Live operator checks still needed |
| Queue outcomes and health | `app/telegram_responses.py` stores encrypted response work; `app/telegram_health.py` stores aggregate API and queue health | `test_telegram_queues.py`, `test_telegram_interactions.py`, `test_security.py` | No universal exactly-once send guarantee; investigate uncertain jobs before resending |
| Core worker and notice maintenance | `app/worker.py` supervises independent queues; `app/telegram_worker.py` backs off notice errors and identifies missing notice columns | `test_worker.py` | Verify migration and heartbeat in the worker's own environment |
| Independent Discord delivery | `app/discord_delivery.py` defers explicit rate limits, encrypts DM jobs, and never replays uncertain sends | `test_notifications.py`, `test_telegram_queues.py` | Live delivery, Discord permissions, and deployment overlap require staging validation |
| Discord ownership, synchronization, and interaction privacy | `app/discord_bot.py` and `app/discord_state.py` fence the tenant gateway, store command fingerprints, bound command admission, and keep replies ephemeral | `test_notifications.py` | Lease expiry cannot revoke a request already accepted by Discord; do not share one bot across separate tenant databases |

Discord bot message sends use the public discord.py send interface and a stable
nonce for each durable part. Incoming webhooks use a reused, separate webhook
session and confirmed (`wait=True`) sends; the public webhook API does not expose
a message nonce. Neither path promises exactly-once delivery. A visible
rate-limit response defers background work, while a connection failure after
message creation began can leave the result uncertain. No worker retries an
uncertain part or publishes an expired ephemeral response.

Review the [Bot API](https://core.telegram.org/bots/api), [rate guidance](https://core.telegram.org/bots/faq),
[Bot Platform Developer Terms](https://telegram.org/tos/bot-developers),
[Telegram Terms](https://telegram.org/tos) and [Privacy Policy](https://telegram.org/privacy)
before going live. Aiogram use is not evidence that a deployment complies.
Operators must ensure B/S/T listing and vendor policies allow only lawful,
platform-permitted activity. Not processing payments does not settle that
question. Before enabling automatic COA collection with external AI processing,
review user notices, consent, data minimization, encryption at rest, deletion
requests, and provider retention. Configure an accessible bot privacy policy
that accurately describes the workflows and storage, and verify that those
disclosures match the deployment.

### Validation

Run `python -m pytest -q tests`; repository-root pytest also tries to collect
archived non-UTF-8 files. To run `tests/test_telegram_queues.py` against an
external database, set `GTT_QUEUE_TEST_DATABASE_URL` to a **disposable, empty
migrated database**, never a deployment database. The suite inserts test data.
Historical revision `a1b2c3d4e5f6` now binds real booleans on PostgreSQL, and
certificate rollback drops the foreign key before the supporting index on MySQL.
Fresh upgrades, downgrades through the certificate and B/S/T notice revisions,
and re-upgrades were verified with disposable PostgreSQL 15 and MySQL 8.4
databases. Bot API tests mock Telegram; run the operator checks above on an
approved test bot before rolling out to a live installation.
