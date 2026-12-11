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
Inbox and delivery polling run separately from each other and from result
analysis so a long analysis call cannot stall them. The Aiogram event loop does
not run Flask or SQLAlchemy work.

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
| Identity and permission checks | `getMe`, `getChatMember`, `getChatAdministrators` |
| Files | `getFile` and Aiogram file streaming, with both metadata and stream limits |
| Bot management | `setWebhook`, `deleteWebhook`, `setMyCommands` |

Aiogram 3.34 supports ephemeral parameters, reply references, and the edit and
delete methods natively. No alternate Bot API HTTP client is used. Telegram Bot
API file downloads are limited to 20 MiB or the lower workflow limit.

- By default new messages are admitted at 20 per second per bot, 1 per second per
  numeric private chat, and 15 per minute per group or channel, shared by all topics for
  the same configured chat ID. Use a single numeric destination ID consistently:
  a channel alias and its numeric ID are not resolved to the same bucket.
- Edits/deletes, callback acknowledgments, and other calls have separate
  budgets. An API `retry_after` pauses all classes for that bot in the shared
  database. Pending synchronous calls wait a bounded time for local capacity;
  they do not wait through a Telegram-imposed pause.
- Invalid credentials temporarily suspend that credential fingerprint. Saving
  a different token changes the fingerprint, not the bot's shared rate budget.
  Blocked, unavailable, or not-started private destinations suppress further
  application personal sends for 24 hours. An unchanged malformed request is
  not retried by the transport. A confirmed missing deletion or unchanged edit
  completes without another API request.
- Timeouts, broken connections and server errors can leave an uncertain
  delivery outcome. The transport does not automatically retry those calls.
  The announcement outbox does not buffer calls that need an immediate message
  ID or acknowledgement, such as menus and callback answers, or queue secrets
  such as password reset links.

### Inbox and announcement outbox

- The webhook returns HTTP 200 only after a supported update is durably queued
  or already recorded. At capacity (1,000 active updates or 32 MiB of encrypted
  data), or if the enqueue transaction fails, it returns HTTP 503 with
  `Retry-After`. The inbox deduplicates by bot ID and update ID; for the first
  24 hours it also checks the previous deployment-wide replay ledger. It
  preserves receipt order within a chat and prioritizes callbacks across chats.
- The worker can recover a job interrupted before it starts processing.
  Once processing starts, an interruption might have produced side effects.
  After the 10-minute lease, the worker marks it `uncertain` rather than replaying
  it. The same rule applies to announcement sends. Pending jobs expire after
  24 hours. Terminal jobs discard their payloads and keep outcome metadata for
  seven days (for an announcement, after the last part finishes). Drain the
  inbox before rotating the Flask secret, or keep the previous key in Flask's
  `SECRET_KEY_FALLBACKS` until the inbox drains.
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

1. Use Python 3.11–3.15. Install requirements and back up the primary database.
2. With the web and worker processes stopped, run
   `python -m flask --app app:create_app db upgrade`. For file-backed SQLite,
   verify that both processes see and can write the same volume. Deployments
   must not independently reuse a bot against separate databases.
3. Start the existing web and result-analysis worker processes using their
   unchanged `Procfile` commands. Configure the HTTPS Service Base URL for all
   notification links, including account resets and worker-generated messages.
   A managed public URL takes precedence. Without either configured base,
   interactive workflows that allow a fallback use the current request host;
   account reset links require a configured HTTPS base.
4. Set a webhook secret and register the webhook from Telegram Config. Only
   `message`, `channel_post`, `edited_message`, `edited_channel_post`, and
   `callback_query` are subscribed. Keep the WSGI origin behind the trusted
   proxy, which must overwrite forwarded headers, before enabling a CIDR allowlist.
5. On a test bot, verify account linking, a public results menu, a permitted
   B/S/T action, COA intake and cleanup, and a status announcement. Do not use
   production credentials for automated tests.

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

If rollback is needed, stop intake and drain or account for pending jobs before
stopping the new worker. The additive tables can remain in place when restoring
the previous application and requirements; downgrading `57b51ec9bd31` drops
the queues. Do not downgrade into a version that sends generated passwords or AI
retorts without accounting for those security and privacy regressions. Reset
links issued by this version require this version's completion endpoint.

## Behavior and compliance traceability

| Requirement | Safeguard and location | Automated evidence | Operational dependency or limitation |
|---|---|---|---|
| Bot API methods and file limits | `app/telegram_client.py` uses typed methods and bounded streaming | `test_telegram_aiogram.py`, `test_notifications.py` | No live Telegram traffic was used for development |
| Flood control and group topics | `app/telegram_limits.py` reserves capacity and persists shared pauses | `test_telegram_aiogram.py`, `test_telegram_queues.py` | Workers must share rate storage and have synchronized clocks |
| Webhook secret and replay defense | `app/routes.py` verifies the secret and caps the body at 1 MiB; `app/telegram_queue.py` records the encrypted update before acknowledgment | `test_security.py`, `test_telegram_aiogram.py`, `test_telegram_queues.py` | Keep the worker running and the current and fallback secrets available |
| Private message eligibility | `app/notifications.py` requires an active user's matching numeric Telegram user and private chat IDs | `test_notifications.py`, `test_registration_setup.py` | The notification preference still selects the provider; there is no new `/stop` or membership-state workflow |
| Credentials and chat privacy | `app/telegram_client.py` returns safe error categories; `app/password_reset.py` binds the link to current account state | `test_telegram_aiogram.py`, `test_notifications.py` | Review historic debug logs, proxy configuration, and provider retention |
| B/S/T, COA, public results, and group mentions | Existing workflows run from the inbox; digests use independently tracked batches | `test_bst.py`, `test_telegram_interactions.py`, `test_telegram_review_cleanup.py`, `test_notifications.py`, `test_telegram_queues.py` | Live operator checks still needed |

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

### Remaining work before a production-readiness claim

Live checks with an operator-approved non-production bot, richer admin health
metrics, and provider or permission recovery still need work. Telegram's API
does not provide universal exactly-once sends. No live Telegram account or
destination was used for these tests.

### Validation

- Python 3.12.10 with Aiogram 3.34.0. Bot API calls in automated transport tests
  were mocked. No production webhook was changed.
- SQLite migration from the previous head, rollback to the previous head, and
  existing `result-analysis-worker --once` startup passed.
- Independent Python processes using the same SQLite rate store correctly
  competed for one message slot across two topics in the same group.
- A local Chromium check verified default rate controls, saving and reloading
  lower limits and suspension, removal of retort settings, and moving the reset
  token fragment into the form without keeping it in the address bar.
- MySQL 8.4 completed the full Alembic upgrade and a queue revision downgrade
  and re-upgrade. PostgreSQL 15 completed the queue revision upgrade,
  downgrade, and re-upgrade against a disposable predecessor schema. A
  **fresh PostgreSQL install is still blocked** by historical revision
  `a1b2c3d4e5f6`, which compares PostgreSQL boolean columns with integers.
- The database-backed tests passed on SQLite, MySQL 8.4, and the PostgreSQL 15
  fixture. They exercised concurrent webhook intake and claims, lease recovery,
  isolated provider retries, and multipart delivery.
- `python -m pytest -q tests` passed 588 tests and 57 subtests. Repository-root
  pytest also tries to collect archived non-UTF-8 files. To run
  `tests/test_telegram_queues.py` against an
  external database, set `GTT_QUEUE_TEST_DATABASE_URL` to a **disposable, empty
  migrated database**, never to a deployment database. The suite inserts test data.
