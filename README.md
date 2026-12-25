# Group Test Manager

Group Test Manager is a Flask-based web app for coordinating group lab tests, participant requests, cost sharing, result publishing, and notification-driven follow-up without spreadsheets.

This README is a practical how-to guide for every major feature in the app.

Quick admin one-pager: [ADMIN_QUICK_START.md](ADMIN_QUICK_START.md)

Release notes: [CHANGELOG.md](CHANGELOG.md)

## Table of Contents

- [What This App Includes](#what-this-app-includes)
- [Application Map](#application-map)
- [Setup and Run](#setup-and-run)
	- [1. Install](#1-install)
	- [2. Configure Environment](#2-configure-environment)
	- [3. Apply Migrations](#3-apply-migrations)
	- [4. Create Initial Admin User](#4-create-initial-admin-user)
	- [5. Run](#5-run)
	- [6. Complete the Legal Deployment Fields](#6-complete-the-legal-deployment-fields)
- [Feature How-To (By Role)](#feature-how-to-by-role)
- [End User How-To](#end-user-how-to)
	- [Register and Login](#register-and-login)
	- [Reset Password](#reset-password)
	- [Update Your Profile](#update-your-profile)
	- [Use Dashboard](#use-dashboard)
	- [Request Participation](#request-participation)
	- [Update Your Participation Status](#update-your-participation-status)
	- [View Results (My Results)](#view-results-my-results)
- [Admin How-To](#admin-how-to)
	- [Branding and Appearance](#branding-and-appearance)
	- [Create Group Test](#create-group-test)
	- [Edit Group Test](#edit-group-test)
	- [Delete Group Test](#delete-group-test)
	- [Manage Participants (Per Test)](#manage-participants-per-test)
	- [Admin Action Queue (Cross-Test)](#admin-action-queue-cross-test)
	- [Manually Add Participant](#manually-add-participant)
	- [Set Results Link Quickly](#set-results-link-quickly)
	- [Manage Public Results](#manage-public-results)
	- [Configure and Review Automated Result Analysis](#configure-and-review-automated-result-analysis)
	- [Manage Users](#manage-users)
	- [Manage Payment Options](#manage-payment-options)
	- [Notification Templates](#notification-templates)
	- [Notification Config](#notification-config)
	- [Telegram Config](#telegram-config)
	- [Telegram Command Templates](#telegram-command-templates)
	- [Send Notifications to Test Participants](#send-notifications-to-test-participants)
	- [Export Test Data](#export-test-data)
- [Object Storage and Result Image Upload How-To](#object-storage-and-result-image-upload-how-to)
	- [Configure Storage](#configure-storage)
	- [AWS S3 Settings Example](#aws-s3-settings-example)
	- [DigitalOcean Spaces Settings Example](#digitalocean-spaces-settings-example)
	- [Upload and Display Behavior](#upload-and-display-behavior)
	- [Bucket Policy and Security Recommendations](#bucket-policy-and-security-recommendations)
- [Access and Visibility Rules](#access-and-visibility-rules)
- [Notification Template Variables](#notification-template-variables)
- [Testing and Validation](#testing-and-validation)
- [Troubleshooting](#troubleshooting)
	- [Storage Upload Says Disabled or Misconfigured](#storage-upload-says-disabled-or-misconfigured)
	- [Images Upload But Do Not Render](#images-upload-but-do-not-render)
	- [Notifications Not Delivering](#notifications-not-delivering)
	- [Migration Errors](#migration-errors)
- [Key Files](#key-files)

## What This App Includes

- Account registration, login, logout, profile management, and password reset.
- Optional customer branding with private drafts, responsive previews, publication history, and light/dark themes.
- Group test lifecycle management (recruiting, ready_for_payment, testing, closed).
- Participant request, approve, deny, reopen, and status management.
- Cost split automation with donor-credit logic.
- Admin Action Queue for cross-test pending approvals.
- Dashboard controls for search, grouping, sorting, and hide/unhide.
- My Results page that combines closed group-test results and public results.
- Public Results CRUD for admins, including itemized lab values.
- Automated extraction of laboratory values from new uploads or administrator-selected public links, with OpenAI, xAI Grok, and Anthropic Claude adapters and mandatory administrator review.
- Result file upload with S3-compatible object storage (AWS S3 or DigitalOcean Spaces), including image and PDF support.
- Payment option matrix with method-aware payment links, destinations, and QR payload previews.
- Telegram bot account linking, webhook processing, status channel posts, digest mode, and Telegram password reset delivery for linked users.
- Editable Telegram status message templates with variables for channel updates and user status replies.
- Admin-managed custom Telegram command templates with variable-based replies.
- Notification templates/configuration for email/Telegram.
- Excel export for test backups/reporting.

## Application Map

- App factory and config: [app/__init__.py](app/__init__.py)
- Data models: [app/models.py](app/models.py)
- Main routes/forms/business logic: [app/routes.py](app/routes.py)
- Notification transport and templating: [app/notifications.py](app/notifications.py)
- Branding settings and workflows: [app/branding.py](app/branding.py), [app/branding_routes.py](app/branding_routes.py)
- Object storage and image validation: [app/storage.py](app/storage.py)
- Templates: [app/templates](app/templates)
- Migrations: [migrations/versions](migrations/versions)

## Setup and Run

### 1. Install

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure Environment

Create a `.env` file in the project root.

Minimum values:

```env
SECRET_KEY=replace-with-random-secret
DATABASE_URL=sqlite:///group_tests.db
```

Optional values:

```env
FLASK_ENV=development
NOTIFICATION_LOG_MAX_BYTES=200000
MAX_CONTENT_LENGTH_MB=12
# Configure only the analysis providers you intend to enable:
OPENAI_API_KEY=
XAI_API_KEY=
ANTHROPIC_API_KEY=
# Optional diagnostic-log overrides (defaults to instance/result_analysis_diagnostics.log at 128 KiB):
RESULT_ANALYSIS_DIAGNOSTIC_LOG_PATH=
RESULT_ANALYSIS_DIAGNOSTIC_LOG_MAX_BYTES=131072
# Public legal-policy fields (set these before production launch):
LEGAL_OPERATOR_NAME=
LEGAL_CONTACT_EMAIL=
LEGAL_MAILING_ADDRESS=
LEGAL_GOVERNING_LAW=
# Change this only when publishing a reviewed policy revision:
LEGAL_EFFECTIVE_DATE=September 12, 2026
```

Notes:

- `SECRET_KEY` is required outside test mode.
- If `DATABASE_URL` is missing, the app falls back to local SQLite.
- `MAX_CONTENT_LENGTH_MB` sets a global request-size ceiling.

### 3. Apply Migrations

```bash
flask --app app db upgrade head
```

### 4. Create Initial Admin User

```bash
flask --app app create-admin --username admin --email admin@example.com --password change-me
```

### 5. Run

```bash
python run.py
```

Run one background worker in a separate terminal/process, including on Core deployments:

```bash
python -m flask --app app:create_app run-worker
```

The worker handles Telegram queues, certificate cleanup, and entitled Discord and
AI services. Run `python -m flask --app app:create_app run-worker --once` to process
one cycle without launching the Discord gateway. That command can perform real
work; use a disposable database for a smoke test. Do not run the legacy
`result-analysis-worker` or `run-discord-bot` commands alongside `run-worker`.

The web and worker must use the same `DATABASE_URL` and `SECRET_KEY`. Discord commands
synchronize when the application, command definitions, or configured scope changes,
not on every gateway restart. Administrators can also use **Admin Settings →
Bot Integrations → Discord → Synchronize Commands**; the worker checks for that
request every five seconds, reloads active custom commands, and shows the latest
result. With a Guild ID, commands synchronize to that guild and globally; without
one, they synchronize globally only. Discord can take longer to propagate global
commands. Existing schedules for the separate `send-user-digests` email command
are unchanged.

#### Scheduler ownership

| Work | Authoritative scheduler | Recovery and overlap |
| --- | --- | --- |
| Telegram intake and callbacks | Tenant worker inbox and callback lanes; Flask only authenticates and enqueues updates | Per-chat ordering, callback priority, durable claims, and expired/interrupted job reaping. |
| Telegram replies, status digests, new-test announcements, and Root outbox handoff | Tenant worker response and delivery lanes | Encrypted deferred responses, serialized digest planning, per-provider/part delivery records, and retention reaping. Root publication itself is polled externally by the Root bridge. |
| Telegram temporary-message and interaction cleanup; B/S/T moderation retries, notices, and expired conversations | Tenant worker interaction-maintenance lane | Time-based database records and per-operation backoff. Claimed notices with an unknown send outcome are not replayed. |
| Discord gateway, command synchronization, and Discord outbox | Entitled Discord service in the tenant worker | Tenant-database gateway lease, bounded command retry and delivery expiration. |
| AI analysis and removed certificate/object cleanup | Separate analysis and storage loops in the tenant worker | Analysis lease/attempt tracking; storage cleanup checks that a removed object is no longer referenced. Manual certificate handling does not require AI. |
| Opt-in personal email digests | Existing operator-managed schedule invoking `flask --app run.py send-user-digests` | Run a single non-overlapping schedule per tenant; it is **not** started by `run-worker` or provisioned by the control plane. Mailjet acceptance is recorded per user. |
| Account-link and password-reset expiration | Request-time validation, not a recurring worker job | Expired links are rejected on use. The repository does not schedule cleanup of old bot-link token rows or the Root nonce pruning helper. |
| SaaS provisioning, lifecycle billing, support expiry, infrastructure checks, backups, and decommissioning | The separate SaaS **control-plane** worker | Hourly/daily idempotency keys and leased control-plane jobs; never duplicate these jobs in a tenant worker. |
| Database schema upgrades | Managed `PRE_DEPLOY` job (manual CLI for standalone installs) | Deployment step, not a recurring job; normal Gunicorn startup does not run it. |

On legacy topology, `result-analysis-worker` owns the Telegram, analysis, and
storage loops, and `run-discord-bot` owns Discord. Do not run those entry points
alongside `run-worker`. Check existing customer-side schedules before cutover:
the repositories cannot show external schedules that operators configured separately.

**Bot Integrations → Background processing** reports the general worker's last
database-backed heartbeat, loop failures and recoveries, pool use, and AI queue
state. It does not assert provider health from configuration alone. **Telegram
Configuration** separates accepted updates from inbox activity, ownership
observations, and outbound outcomes. If ownership is unverified after upgrading,
check the live webhook and confirm that this deployment should own the bot before
re-registering. The admin status check remains available during outbound
suspension and does not register, unregister, or send anything.

#### Discord operations

- Configure one Discord bot per tenant. Gateway ownership is leased in the tenant
  database. Two deployments with independent databases must not share a bot token;
  tenant-local coordination cannot enforce ownership or a shared rate budget.
- Background bot notices and explicitly configured public webhooks use the durable
  queue. Private notices require a linked, active user who has selected Discord;
  they never use the public webhook. Password reset links are not queued for Discord
  and continue through the email fallback.
- In **Bot Integrations**, review the gateway state, last connection, heartbeat
  latency, command-sync status, queue age, rate pauses, and delivery outcomes.
  The interaction latency values are means. Rate-limit counters only include
  responses surfaced by discord.py, not every wait handled inside the library.
- For invalid credentials, save a corrected token. For channel permission
  failures, restore the bot's channel permissions; a relevant gateway permission
  update can clear the block. A linked member can reopen a DM and use `/start` with
  a profile link token. A blocked destination is not probed on a timer.
- Use **Suspend Discord background delivery** to pause new background sends without
  publishing interaction responses elsewhere. Pending messages still expire.
  Investigate an uncertain result at the destination before resending. If a menu
  expires or the worker restarts, reopen it with `/publicresults`.
- A failed sync reports a retry or the need for review. Check the configured guild
  and permissions before requesting it again. The worker refuses to overwrite a
  scope containing unrecognized commands. If access to the former guild has been
  removed, review its obsolete commands manually.

### 6. Complete the Legal Deployment Fields

The public `/terms` and `/privacy` pages are linked from every page footer and from account registration. Before production launch:

1. Set `LEGAL_OPERATOR_NAME` to the actual person or legal entity operating the deployment.
2. Set `LEGAL_CONTACT_EMAIL` to a monitored address for legal notices and privacy requests.
3. Set `LEGAL_MAILING_ADDRESS` when applicable law or your business practice requires one.
4. Set `LEGAL_GOVERNING_LAW` only after choosing the correct jurisdiction with counsel.
5. Have qualified counsel review both policies against the operator's location, users, vendors, retention schedule, and actual practices.
6. If Google Analytics is added outside this repository, implement a compliant consent mechanism where required and update the policy before enabling advertising features, Google Signals, user-ID measurement, or additional data collection.

The repository does not currently install a Google Analytics tag. The Privacy Policy discloses Analytics conditionally so an operator cannot mistake policy text for an implemented consent or tracking configuration.

## Feature How-To (By Role)

## End User How-To

### Register and Login

New usernames and username changes reject whitespace anywhere, including leading/trailing spaces, tabs and Unicode whitespace. Existing usernames remain usable without being silently renamed. This policy applies to registration, admin creation, profile changes, CLI creation and managed provisioning.

1. Open Register.
2. Enter username, email, password, and optional Telegram username.
3. Submit and log in from the Login page.

### Reset Password

1. Open Password Reset.
2. Enter your username.
3. Choose delivery channel (email or Telegram).
4. Open the single-use HTTPS link from your notification and choose a new password within 30 minutes. Requesting a link does not change your password.

Telegram note:

- Telegram reset requires a linked bot chat. If not linked, open the bot and press Start first, then retry Telegram reset.

### Update Your Profile

1. Open My Profile.
2. Edit username, email, Telegram username, and notification preferences.
3. Optionally set a new password.
4. Save Profile.

Telegram bot commands:

- Bot commands are handled in private chat with the bot. Group/status-channel messages are ignored for command replies.
- The exception is `/testing`, which can reply in a group or channel with signup/login links to the app.
- `/tests` lists tests visible to your account, ordered by test number ascending.
- `/mytests` lists only tests where you have a pending, approved, or denied participation record, ordered by test number ascending.
- Telegram test lists include per-test clickable command hints under each item, such as `/status_<test_id>` and, when eligible, `/join_<test_id>`.
- `/testing` returns the base app links for sign up and login.
- `/status <test_id>` shows your current interaction status for that test. If the test is closed and you are marked paid, it returns the test results URL.
- `/join <test_id>` submits a join request for recruiting tests.

### Use Dashboard

Dashboard shows tests based on visibility rules:

- Recruiting tests are visible to all authenticated users.
- Testing/Closed tests are visible to admins and approved participants.

Steps:

1. Use search to find tests by title/metadata.
2. Use Group By and Sort controls.
3. Click Request Join on recruiting tests.
4. Click Hide to remove a test from your personal dashboard view.
5. Use the show-hidden option to unhide as needed.

### Request Participation

Two paths are available:

1. Quick request from Dashboard card.
2. Detailed request from test detail page.

State behavior:

- Pending requests show as pending.
- Denied requests show denial reason (if provided).
- If denied and still recruiting, you can reapply.

### Update Your Participation Status

If approved:

1. Open a test detail page.
2. Click Update My Order and Payment Status.
3. Update order progress and notes, then save.
4. To report payment, use **Report Payment** on the test's Available Payment Methods panel (or the payment button in Update My Status). A modal contains the full submission flow.
5. Select the method used, enter the amount paid, and provide the proof requested for that method: one image, one transaction ID, either, or both.
6. Submit for administrator review. The button becomes **Update Payment** and reopens saved details while pending or after denial. Verified payments use **View Payment** with read-only details.

Payment verification behavior:

- Reporting payment raises an administrator review item in the Action Queue. Only an administrator confirmation marks your lab fees as paid, which is what unlocks paid results.

Payment method behavior:

- Payment methods and reporting are available in ready_for_payment, testing, and closed tests. A submitted method/destination/network and its proof requirements are preserved with the report, including after administrators edit or deactivate the option. Order-status updates do not change payment reports.

### View Results (My Results)

1. Open My Results.
2. Use search/group/sort to filter combined results.
3. Click Open Results for source link.
4. If a thumbnail exists, click it to open full-size modal image.
5. If the result file is a PDF, the modal opens an embedded PDF preview and includes a direct download action.

Note:

- Group test result images are issued through authenticated signed URLs.
- You must be an approved participant whose lab-fee payment an administrator has verified (or admin) to open group test result images.

## Admin How-To

### Branding and Appearance

Open **Admin → Settings → Branding & Appearance**. Any customer administrator can
enable customer branding; no platform approval or separate feature entitlement is
required. Your existing `customer.grouptest.online` address stays the same.

Enter an app name, optional short name, tagline and welcome text. Upload a primary
logo, optional logo for dark backgrounds, and browser icon. Images must be PNG,
JPEG, or WebP, no larger than 2 MB or 16 megapixels. Images are resized and stored
in GTM's database, so branding does not require result-file storage. Include the
database in your backups to retain branding images and revision history.

Choose System Sans, Figtree, or Lora, plus accent, navigation, and surface colors
for light and dark themes. Fonts are served locally. Link and button text colors
adjust for readability; invalid surface colors show a contrast error. Layouts and
status colors remain consistent across customers.

**Save draft**, review the private previews at phone/tablet/desktop sizes, then
**Publish saved draft**. Draft changes do not affect members or outgoing messages.
Preview pages use sample content with interactions disabled. Published history
records the administrator, action, and timestamp; choose a revision to restore
and publish it. Concurrent edits are rejected with a request to reload.

**Discard draft changes** copies the published settings back into the editor.
**Return to GTM branding** disables customer branding while keeping your custom
draft. Legal operator details, integration credentials, and member preferences
are not reset. A small “Powered by GTM” credit remains on branded sites and in
branded email footers and bot help output.

Optional support email and HTTPS user/admin help links replace the corresponding
branding links. Administrator help remains restricted to admins. Built-in Terms
and Privacy pages use your brand and operator/contact details; blank legal fields
retain deployment-level defaults. Platform billing and support-access endpoints
are unchanged.

Published branding supplies the default email sender display name and a branded
email wrapper, preserving the original message body. It also supplies default bot
wording and the default Discord webhook name. Existing custom templates and
explicit webhook names remain intact. Templates can use `{{ brand_name }}`,
`{{ brand_short_name }}`, `{{ brand_tagline }}`, and `{{ brand_support_email }}`.
Sender addresses, bot usernames/avatars, and credentials remain managed through
their existing integrations. Email logos use the configured public service URL;
when none is configured, the email still includes the brand name without a logo.

Members can change **Appearance** in the footer to Light, Dark, Device preference,
or Site default. Signed-in choices follow the account across devices; anonymous
choices are remembered in that browser. Device preference reacts to device theme
changes. Existing deployments default to the original light appearance.

Apply migration `e7a9b1c3d5f6` with `flask --app run db upgrade` before deploying
this code. No live database is changed by the automated review scripts.

### Create Group Test

1. Open Admin -> Create Test.
2. Fill basic metadata (title, vendor, batch, compound, size, dates, description).
3. Add optional tags (comma-separated).
4. Add lab/provider and itemized lab rows.
5. Fill cost fields (lab, shipping, donor-shipping, refund-per-donor).
6. Set status (recruiting, ready_for_payment, testing, or closed).
7. Select allowed payment options for this test if payment collection is in scope.
8. If status is closed, add results link and optional result file upload (image or PDF).
9. Save.

### Edit Group Test

1. Open test -> Edit Test.
2. Update fields, lab rows, tags, and status.
3. Update payment options assigned to the test as needed.
4. Update or remove result file if needed.
4. Save.

Important behavior:

- If status is changed away from closed, results link and result file are cleared.

### Manage Payment Options

1. Open Admin -> Payment Options.
2. Create method entries for Venmo, Cash App, PayPal, Crypto Wallet, or Other.
3. Fill destination details by method (handle, link, wallet address, network, or custom fields).
4. Use generated matrix preview to confirm destination label, payment link, and QR payload behavior.
5. Toggle Active to hide/show options for new assignments.
6. Edit existing options to refine details. Configure accepted proof types (image and/or transaction ID) and require none, at least one, or all accepted types. Existing options default to optional proof. Crypto network suggestions distinguish chain-specific explorers; custom networks remain supported with copyable transaction IDs.
7. Delete unused options. If an option is already assigned or selected, delete safely deactivates it.

#### Payment proof storage

Payment images use the existing S3/Spaces connection and bucket, under the separate `payment-proofs/receipts/YYYY/MM/DD/` prefix. No second bucket or new environment variable is needed. Result public-read ACL settings, public base URLs, and public cache settings are not applied to payment proofs. Proof responses are served by authenticated application routes with `private, no-store`; only the reporting participant and administrators can access them. Result analysis is never run on payment proofs.

Configure any anonymous/public bucket policy or CDN access to cover only the result prefixes, excluding `payment-proofs/*`. A bucket-wide public-read policy overrides an object's default private ACL; putting a file into a separate folder alone does not make it private. The same restriction applies to Spaces/CDN policies. Existing private buckets or results made public individually through the existing upload ACL setting require no new bucket. See [AWS prefix-scoped public access guidance](https://repost.aws/knowledge-center/read-access-objects-s3-bucket).

Images accept JPEG, PNG, and WebP up to 8 MB. The server validates and re-encodes them to strip metadata and honor phone orientation. Earlier submissions retain their evidence for review history; failed database saves clean up newly uploaded objects. Proof retention follows the application's existing database/object-storage retention procedures; automatic historical-proof expiry is not introduced here.

Deploy this change with the normal database migration (`flask --app run.py db upgrade`) before serving the updated application. The migration defaults existing payment options to optional proof and leaves existing payment claims reviewable.

### Delete Group Test

1. Open Edit Test.
2. Use Delete Test in the danger area.
3. Confirm.

### Manage Participants (Per Test)

1. Open Admin -> Manage Participants from a test.
2. Approve pending requests.
3. Deny with required reason.
4. Reopen denied requests.
5. Remove participant if needed.
6. Review the pricing status above the participant list. During unlocked **Recruiting**, approvals, removals, donor changes, and budget edits recalculate all approved cost-sharing participants automatically. These updates do not send payment notifications.

Shares freeze when a test leaves Recruiting, before status notifications or digests are queued. Returning to Recruiting keeps them frozen until an administrator uses **Unlock and Recalculate**, reviews the proposed charges, and confirms. Outside Recruiting, **Review Cost Changes** provides a one-time recalculation with confirmation and keeps pricing frozen. A preview expires if the roster, payments, or cost inputs change.

Participants approved after freezing are late buy-ins. They default to the frozen non-donor share, with an individual override on approval or the participant editor. Administrators can also change the default for future buy-ins without altering existing charges. Late buy-ins remain outside the original cost-sharing pool, including after an explicit unlock. Bulk approval uses the saved default; if no unambiguous default exists, set or confirm one first. No partial batch is approved on a pricing error.

These participants are labeled **Additional member** in participant lists and
their own dashboard/test status. The cost summary explains that additional members
do not count toward the original participant base or donor refund calculation;
their buy-in charges are separate. **How the split works** remains collapsible and
is available on older tests too. If an older test has no original saved breakdown,
the explanation uses its current cost-sharing details while preserving individual
assigned charges.

The group detail list retains one **Amount Owed** column: the assigned charge less the recorded payment, with a minimum of zero. Frozen summaries and exports use the saved cost basis. Payment forms, notification template `amount_owed`, bot status, and export participant charges use each participant's assigned charge, including individual overrides. Recalculation preserves recorded payments, payment evidence, and verification records.

Apply `flask --app run.py db upgrade` before running this version. Existing tests outside Recruiting are frozen without changing historical charges. Historical non-donor charges provide the late buy-in default only when consistent; otherwise an administrator must confirm a default. Historical rates that cannot be established display as **Not recorded**.

Payment controls on each approved row:

- **Review Payment** opens the shared review modal with amount, destination, network, image, transaction ID, explorer link, and submission history. **Approve Payment** marks fees paid and records the reviewer; stale report versions cannot be approved.
- Mark Paid sets payment for participants who have not reported; Unmark Paid revokes a prior verification.
- **Deny Payment** requires a reason, preserves evidence, and notifies the participant through their configured channel (with the existing email fallback). The reason remains visible in the app if delivery fails. Participants can correct and resubmit.
- Unapprove removes approval and any pending payment report; the participant returns to the request flow.

### Admin Action Queue (Cross-Test)

Use as the central inbox for anything requiring administrator approval or attention.

1. Open Admin -> Action Queue.
2. Review completed result-analysis findings and inspect failed analysis runs.
3. Filter participation requests and payment reports by status and keyword.
4. Approve or deny single join requests. **View Proof** opens the same payment review modal used by Manage Participants, with Approve Payment and Deny Payment controls. Decisions return to the current queue filters and page.
5. Select multiple join-request rows for bulk approve/deny.
6. Use Approve All Filtered for large backlogs (it applies only to join requests; pending payment reports are never bulk-approved).
7. Enter confirmation text when prompted for filtered bulk approval.

Items remain in this queue until their attention state is resolved. New features that require administrator approval or intervention must also surface here.

### Manually Add Participant

1. Open Manage Participants for a test.
2. Click Add Participant.
3. Select user.
4. Submit to auto-approve.

If the user was previously denied for that test, the record is reactivated and approved.

### Set Results Link Quickly

1. Open a test detail page as admin.
2. Use quick close/results form.
3. Submit to set link and close test if needed.

### Manage Public Results

1. Open Admin -> Public Results.
2. Create a result with title, summary, tags, link, and itemized lab rows.
3. Optionally upload a result image or PDF.
4. Save.
5. Use Edit to update values or manage certificates.
6. Use Delete to remove entries.

Public Result links open the application's result page, including links in
Telegram and Discord. Login is required by default. To allow anyone with a link
to view published Public Results and their certificates, enable the option in
Admin -> Public Results -> Access Settings. Unpublished results and Group Test
results remain protected. Previously issued signed URLs remain valid until they
expire, and public storage objects may remain accessible independently. Bot
links require a configured public service base URL.

Protected Public Result certificates are watermarked for viewers. Admins can
download the original from the edit or detail page. See the
[certificate protection setup and rollout guide](docs/public-results-protection.md).

On the Group Test and Public Result edit pages, use **Certificates** to add,
rename, reorder, or remove individual reports. A result can have up to eight
certificates. Upload batches are limited by the app's request limit (at most
20 MiB), and each file must meet the configured storage limit. The older
single-file field updates only the cover certificate.

Members can open individual reports from My Results. A result's detail page
shows each certificate beside the findings reviewed and applied from that file.
Private Group Test certificates and their workbook links are available to
administrators and approved, paid participants of closed tests. Removing a
certificate hides it immediately; the result-analysis worker deletes the
underlying file after queued or running analyses no longer need it.

Upgrade the database before deploying this workflow. The migration registers
existing covers as certificates without copying stored files. Back up the
database and report objects before a downgrade: older versions can read only
the cover and do not retain the additional certificate records.

### Tag pages and public result conversations

Open a public result's tag in My Results or on its detail page to see every published
result and its certificates, newest first. Admin → Tags → Copy results link copies
the same page URL. These links use the existing Public Results access setting.

Run `flask --app app db upgrade` and restart the app, worker and Discord bot.
In Admin → Settings → Built-in Bot Commands, enable public result conversations
and configure the public results chat and topic restrictions. Conversations start
disabled. Configure the public service URL and the active Result Analysis provider
and key. A blank conversation model uses that provider's configured model. The
provider can request public results, certificate availability and admin notes through
read-only tools. GTM can supply additional evidence before the final answer. Open
**Result Analysis → Assistant settings, usage and testing** to preview answers,
inspect public evidence, set usage limits and enter model rates for cost estimates.
The app keeps certificate files and private test records out of the prompt and builds links locally.
Public replies can include findings even when opening a page requires login.
Private mode uses Telegram ephemeral group responses and Discord direct messages.

- Telegram needs the configured bot username and delivery of group messages. Grant
  admin access or disable group privacy in BotFather and re-add the bot if needed.
- Discord needs View Channel and Send Messages, plus Send Messages in Threads where
  applicable. Direct mentions work with the message events enabled by the bot.
  To receive follow-ups with the reply ping turned off, enable Message Content Intent
  in the Discord developer portal and set `DISCORD_MESSAGE_CONTENT=true` before restarting.
- Ask `@BotName what were the results for Shed GB#3 Tirz 30?` or compare batches.
  Select a suggested batch when prompted. Reply or mention the bot again within the configured memory window (30 minutes by default) to
  continue. Separate M/P and Endo records for the same item appear together.
  Configure additional aliases one per line, e.g. `tz = tirzepatide`. Defaults allow
  five questions per user per minute and 500 total per UTC day.

Use **Result Analysis Settings → Public bot facts** to publish, edit or delete shared
notes. Group admins and linked GTM admins can each use `/learn` in groups enabled for public results. Restrict the public results allowlist to trusted groups. After upgrading, run
`flask --app app peptide-catalog --backfill`. See the [assistant operator guide](docs/peptide-assistant.md)
for catalog updates, testing, fact visibility and rollback.

### Configure and Review Automated Result Analysis

Result analysis extracts what a laboratory report states; it does not make medical or safety judgments. Nothing is written into published result fields until an administrator reviews and applies it.

Initial setup:

1. Apply the latest migration with `flask --app app db upgrade head`.
2. Open Admin Settings -> Result Analysis.
3. Configure one or more providers: OpenAI, xAI Grok, or Anthropic Claude. Environment variables are preferred over database-stored keys.
4. Keep unused providers disabled and choose one active provider.
5. Use each provider's text-only connection test. Connection tests do not transmit a report.
6. Confirm the shared `run-worker` process is running.
7. Enable automatic analysis only after the selected provider passes the fixture/operational checks.

Workflow:

- Automatic analysis queues each eligible new Group Test or Public Result certificate separately after the upload commits.
- Saving or changing a result link does not queue it automatically.
- On an edit page, choose a certificate and use Analyze Uploaded File, or use Analyze Linked Result for an external link. A manual run can explicitly use any enabled provider.
- Public links can point directly to a PDF/image or to a page with readable report text, an identifiable report download, or an unambiguous report image. Linked files may be on another public host; every request and redirect is subject to public-address, size, and timeout checks. ILS and SteriGenix public verification links also support structured results with supported sections.
- Nexora verification links are submitted to its designated verification service to obtain the report PDF; treat links containing verification codes as sensitive. Replaced, withdrawn, and under-correction reports are rejected.
- Other JavaScript-only pages, ambiguous images, private downloads, and browser/CAPTCHA challenges may not be accessible to the worker. Unsupported structured report sections are rejected rather than silently omitted. In these cases use an accessible certificate file or ask the laboratory for approved access; the worker does not run a browser or bypass verification.
- Open Review Findings when processing completes. Accept or reject individual suggestions, edit accepted values if necessary, and optionally append report metadata to the description/summary.
- Group Test analysis fills only blank existing lab-test rows. It never creates a Group Test row or overwrites a non-empty result.
- Public Result analysis proposes canonical rows and does not replace an existing canonical result.
- Explicit laboratory Net, Average, or Batch Average values are preferred. The application never calculates a missing average from vial readings.
- Provider selection is fixed on each run. A provider failure never silently sends the report to another provider.
- Recent sanitized provider diagnostics appear on Admin Settings -> Result Analysis. Entries contain bounded status/code/request-ID context, not API keys, report contents, or raw responses.
- When enabled under Built-in Bot Commands, linked Telegram users can submit a PDF/image or public link with `/submitcoa`. Reviews stay in the invoking chat/thread unless a review chat/thread is configured. A linked active administrator names the result, selects or edits findings and metadata, then publishes or rejects it from the inline review; temporary messages are deleted best-effort and the retained review message links to the published Tracker result.
- Users can also reply to the bot's COA instruction prompt with a file/link. Optional watching collects COAs without a command in explicitly allowed chats/topics. Telegram `/publicresults` menus support private ephemeral group replies and configurable automatic cleanup of the menu and initiating command. Cleanup shares the existing result-analysis process; no additional worker or hosting component is required. Apply database migrations and restart the existing processes. See [Telegram workflow configuration and BST moderation](docs/telegram-workflows.md).
- B/S/T supports group-wide vendor approvals by application or direct approval, per-topic listing rules, optional email verification, community vouches, and shared or independent cooldown pools. Review applications in the mixed Admin Action Queue, B/S/T Vendors menu, or `/bstadmin`. Cooldown changes show affected locations before confirmation and preserve recent usage when a topic moves. The existing worker handles background moderation and notices. See the [B/S/T upgrade and operations guide](docs/bst-group-sellers.md).
- The diagnostic file defaults to 128 KiB, is hard-capped at 1 MiB even if misconfigured, and discards its oldest complete entries when full. It is operational and may reset on a redeploy or differ between separately deployed web/worker filesystems.

Supported sources and limits:

- Uploaded PDF/JPEG/PNG/WebP/GIF files use the effective Storage Config format allowlist. GIF analysis uses the first frame.
- PDFs that open with an empty password are supported; PDFs requiring a password are not.
- Regular public HTTP/HTTPS PDF, image, and bounded static HTML pages are supported. Login-required, cookie-dependent, authenticated, CAPTCHA, and anti-bot bypass workflows are not supported.
- Defaults are 20 MB per report, 25 PDF pages, 2 MB HTML, three redirects, and three worker attempts. The admin settings may lower the document/page limits but not raise their safety ceilings.
- Grok receives locally extracted PDF text and ordered PNG page renders. Claude receives inline base64 PDF/image blocks. Provider Files APIs and external search/tools are not used.

### Manage Users

1. Open Admin -> Manage Users.
2. Create users or edit existing users.
3. Toggle active state.
4. Trigger password reset delivery for selected user.

**Merge Duplicate Accounts** lets an administrator choose a primary account, preview the duplicate's records and confirm the merge. The primary keeps its username, email, password, permissions, active state and notification preferences. Records unique to the duplicate transfer to the primary. For shared tests, explicitly choose the membership details, assigned charge and recorded payment/verification to retain; amounts are never automatically added. Both proof histories and notes survive, with the unselected payment history archived separately from the current report.

Conflicting Telegram, Discord and Root links require a choice; otherwise missing links transfer. Recruiting funding shares recalculate quietly after the merge, while frozen shares stay fixed. Related ownership, reviewer references, hidden tests and digest records transfer. Existing sessions and unused bot-link tokens for both accounts are invalidated. The duplicate is removed and an audit record preserves the decisions and original participant values. System accounts cannot be merged; you cannot merge away your signed-in account or the last active administrator.

Transferred and combined participant rows use the primary account's username and retained Telegram handle on participant lists, payment review and exports. The migration also repairs stale participant names from earlier merges using their audit records, while preserving subsequent manual identity edits, assigned charges, paid status and proof histories.

Deploy with `flask --app run.py db upgrade`. The account-merge migration adds audit/history metadata and prevents SQLite from reusing deleted user IDs. No existing username is rewritten.

Deactivation behavior:

- Deactivating a user immediately signs them out of every active web session (existing cookies stop working) and blocks all linked Telegram/Discord commands, payment/COA submissions, and link-token binding for that account.
- Password reset silently skips deactivated accounts (the public response stays uniform and no new password is issued or delivered).
- Re-enabling a user restores all of that access.
- Administrators cannot deactivate their own account.
- Account-free bot use is unaffected: unlinked users can still run public group commands such as `/testing` and scope-permitted `/publicresults` browsing.

### Notification Templates

1. Open Admin -> Manage Templates.
2. Create or edit template fields:
- email subject
- email body
- telegram body
3. Mark defaults for password-reset and registration-welcome templates.
4. Mark templates hidden from participant-notify picker if needed.
5. Use Open Telegram Status Template Config to jump to Telegram status-specific templates.

### Notification Config

1. Open Admin -> Notification Config.
2. Configure Mailjet keys/sender email.
3. Optionally enable debug logs.
4. Save.

### Telegram Config

Telegram uses Aiogram 3.34 and requires Python 3.11 or newer (below 3.16).
See the [Telegram transport and rollout guide](docs/telegram-aiogram.md) for
migration steps, rate limits, troubleshooting, and deployment limitations.
After upgrading, re-register the webhook from **Telegram Config** to establish
ownership and receive membership updates. Use one bot per shared database,
keep the SQLite `.telegram-rate` sidecar if applicable, and check **Telegram
Health** to verify worker and queue activity.
Automated AI retorts were removed; COA analysis still uses the configured provider.

1. Open Admin -> Telegram Config.
2. Configure Telegram bot token and bot username.
3. Configure Telegram webhook URL override (optional), a required webhook secret, and allowed source IP CIDRs (optional).
4. Configure Telegram status chat target. Thread targets are supported using chatId_threadId format.
5. Configure digest mode and digest window.
6. Edit Telegram status message templates (linked from Notification Templates) and variables for:
- digest header
- digest line item
- digest participants line
- new-test channel post
- user /status no-request reply
- user /status denied reply
- user /status completed+paid results reply
- user /status approved reply
- user /status pending reply
7. Set service base URL (used for fully qualified links in templates and Telegram message links).
8. Use Register Telegram Webhook / Unregister Telegram Webhook actions to manage bot webhook from the UI.
9. Save.

### Telegram Command Templates

1. Open Admin -> Telegram Commands.
2. Add a command in slash format (for example `/pricecheck`).
3. Add optional category and description (both shown in `/help` under custom commands).
4. Set argument policy:
- `any`: accept any args or none
- `none`: reject commands that include args
- `required`: require args after command
- `regex`: require args that match your regex pattern
5. Optionally set per-command rate limits by entering both:
- rate limit window (seconds)
- max calls in that window
6. Optionally allow command execution in groups/channels and scope it using:
- allowed chat IDs (comma-separated)
- allowed topic thread IDs (comma-separated)
7. Optionally customize argument failure and rate-limit messages.
8. Add reply text and optional placeholders:
- `{{ username }}`
- `{{ first_name }}`
- `{{ tg_username }}`
- `{{ command }}`
- `{{ args }}`
- `{{ message_text }}`
- `{{ chat_id }}`
9. An optional configured command image, GIF, or Telegram-converted MP4 loop is shared with Discord. Discord reads and attaches at most 8 MiB per invocation; larger or unavailable media falls back to the configured text or a temporary-unavailable message.
10. Save as active.

Notes:
- Built-in commands remain reserved and cannot be overridden (`/start`, `/help`, `/tests`, `/mytests`, `/testing`, `/status`, `/join`).
- Reserved prefixes `/status_` and `/join_` are blocked to preserve clickable test actions.
- Rate-limit message placeholders support `{{ command }}` and `{{ chat_id }}`.
- If allowlists are set, the command only runs when both chat and thread restrictions match.

### Send Notifications to Test Participants

1. Open a test detail page as admin.
2. Pick a notification template in Notify Test Participants.
3. Send.

The app renders participant-specific values (including amount owed) per recipient.

### Export Test Data

1. Open test detail page.
2. Click Export to Excel.
3. Download `.xlsx` backup/report.

## Object Storage and Result Image Upload How-To

Result files are optional and uploaded to S3-compatible storage.

### Configure Storage

1. Open Admin -> Storage Config.
2. Enable object storage uploads.
3. Select provider:
- AWS S3
- DigitalOcean Spaces
4. Set bucket/space name.
5. Set region.
6. Set Access Key ID and Secret Access Key.
7. Optionally set endpoint URL.
8. Keep Upload with public-read ACL disabled for private-bucket mode.
9. Set signed URL TTL (seconds). Recommended: 60.
10. Set path prefix, max upload size, and allowed formats.
11. Save.

### AWS S3 Settings Example

- Provider: AWS S3
- Bucket: `my-group-test-results`
- Region: `us-east-1` (or your region)
- Endpoint URL: blank (usually)
- Public Base URL: optional (blank usually fine)

### DigitalOcean Spaces Settings Example

- Provider: DigitalOcean Spaces
- Bucket/Space: `my-results`
- Region: `nyc3` (or your region)
- Endpoint URL: `https://nyc3.digitaloceanspaces.com`
- Public Base URL: `https://my-results.nyc3.digitaloceanspaces.com`

### Upload and Display Behavior

- Upload on Group Test create/edit when results are present.
- Upload on Public Result create/edit.
- Thumbnails and modal previews are fetched through app-controlled authenticated routes.
- Group Test certificates and Public Results with protection disabled use short-lived signed object URLs.
- Group test result images require admin access or approved participation whose lab-fee payment an administrator has verified in that test.
- Public Result certificate access follows the anonymous viewing and protection settings.
- PDFs are supported for result uploads and render in embedded modal preview with download option.
- Replacing image deletes old object best-effort.
- Clearing image removes object key and attempts remote delete.

### Bucket Policy and Security Recommendations

1. Use least-privilege API keys scoped to target bucket/path.
2. Rotate credentials regularly.
3. Use lifecycle rules for stale object cleanup.
4. Keep secrets in secure env/deployment secret stores.
5. If using private buckets, implement signed URLs (not enabled by default).

## Access and Visibility Rules

- Admin-only routes are protected by login and admin checks.
- CSRF is enabled for forms.
- Group test visibility:
- Recruiting: visible to authenticated users.
- Ready_for_payment/Testing/Closed: visible to admins and approved members.
- Results links/images for group tests are shown only when closed and user is authorized.
- Group test result images specifically require admin or approved participant access with administrator-verified lab-fee payment before signed URL issuance.

## Notification Template Variables

Use double-curly placeholders, for example `{{ username }}`.

Supported variables:

- `username`
- `new_password`
- `amount_owed`
- `amount_paid`
- `test_title`
- `test_link`
- `test_id`
- `login_url`

Telegram status template variables:

- `test_id`
- `test_title`
- `old_status`
- `old_status_label`
- `new_status`
- `new_status_label`
- `new_status_phrase`
- `status`
- `status_label`
- `status_phrase`
- `test_url`
- `mentions`
- `denied_reason`
- `order_status`
- `amount_owed`
- `amount_paid`
- `results_url`

## Testing and Validation

Run full suite:

```bash
python -m unittest
```

Useful focused runs:

```bash
python -m unittest tests.test_schema_migration tests.test_security
python -m unittest tests.test_participant_removal
python -m unittest tests.test_notifications
python -m unittest tests.test_result_analysis tests.test_schema_migration
```

## Troubleshooting

### Storage Upload Says Disabled or Misconfigured

Check Admin -> Storage Config:

1. `storage_enabled` equivalent checkbox is on.
2. Bucket, region, access key, and secret are populated.
3. Endpoint/public URL values are valid for your provider.

### Images Upload But Do Not Render

1. Verify object is present in bucket/space.
2. Verify public URL pattern or custom base URL.
3. Verify object ACL/bucket policy allows read.

### Notifications Not Delivering

1. Verify Notification Config keys.
2. Verify user has channel-compatible address and linked Telegram chat if Telegram delivery is expected.
3. Enable debug logging and inspect notification log in Admin -> Notification Config.
4. For Telegram bot delivery, verify webhook registration status and that bot token includes full value (including colon separator).
5. For Telegram status channel posts, verify status chat target format and optional thread suffix.
6. For Discord, check **Bot Integrations** for an active gateway lease, invalid
   credentials, and queue age. A queued notification has not been sent yet.
   Confirm the worker uses the same database and secret as the web process.
   Investigate uncertain sends before retrying them manually.

### Migration Errors

1. Ensure virtual environment is active.
2. Run `flask --app app db upgrade head`.
3. Confirm DB URL credentials and network access.
4. If logs show `operation=notices category=migration_required`, check
   `python -m flask --app app:create_app db current` from the worker environment.
   Revision `2b7c8de42f19` adds the required B/S/T notice fields. Apply migrations
   through the normal pre-deploy process after confirming the database and backup.
   Other `OperationalError` categories do not by themselves prove a missing migration.

### Result Analysis Stays Queued

1. Confirm the `run-worker` process is running and the tenant has the analysis entitlement.
2. Confirm the selected provider is enabled and has a valid API key/model under Admin Settings -> Result Analysis.
3. If running an isolated check, stop the existing worker first and run
   `python -m flask --app app:create_app run-worker --once`. Inspect the safe
   run status shown on the edit page.
4. Confirm object storage credentials can read uploaded reports; the web preview alone does not prove worker read access.

### Find AI errors in runtime logs

Search for `AI operation=` in the runtime logs of the component that handled the request. Provider tests usually run on the web service. Telegram, Discord and report analysis normally run on the worker. No debug flag is required.

- A warning with `operation=public_result_parser outcome=local_fallback` indicates the assistant switched to local matching. Check `reason` for a response field, timeout or configuration error.
- A warning with `outcome=retry_scheduled` indicates the worker will try again. Follow the same `run_id` across attempts.
- An error with `outcome=failed` identifies a failed operation. Check `provider`, `reason`, exception type and any HTTP status. A delivery error concerns the notification and does not imply the analysis failed.

These runtime entries omit message text, certificate contents, secrets and raw exception messages. The existing Recent Provider Diagnostics panel remains available.

### Result Analysis Provider Test Fails

1. Open Admin Settings -> Result Analysis and review Recent Provider Diagnostics.
2. Use `status_code`, `error_code`, `error_param`, and `request_id` to distinguish credentials, model access, request validation, rate limits, and provider outages.
3. Confirm settings were saved before testing; connection-test buttons use persisted settings.
4. Diagnostic details are sanitized and bounded. Consult the deployment component's platform logs if its local filesystem is separate from the web component.

### Linked Result Cannot Be Analyzed

- Only public HTTP/HTTPS destinations are allowed; private, loopback, link-local, reserved, credential-bearing, and nonstandard-port URLs are rejected.
- Login/cookie-dependent pages and anti-bot challenges must be downloaded by an administrator and uploaded as a result file instead.
- The server must be able to resolve and download the source within the configured timeout and size limits.

## Key Files

- [app/__init__.py](app/__init__.py): app factory, extension wiring, config, CLI.
- [app/models.py](app/models.py): SQLAlchemy models.
- [app/routes.py](app/routes.py): forms, routes, business rules.
- [app/storage.py](app/storage.py): S3-compatible image upload, validation, URL construction.
- [app/result_analysis/diagnostics.py](app/result_analysis/diagnostics.py): sanitized, size-bounded provider diagnostics.
- [app/result_analysis](app/result_analysis): source acquisition, provider adapters, durable worker, extraction validation, matching, and reviewed application.
- [app/notifications.py](app/notifications.py): notification rendering and transport.
- [app/templates](app/templates): UI templates.
- [migrations/versions](migrations/versions): schema migration history.
