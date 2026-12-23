# Telegram COA intake and public-results menus

For Telegram transport, deployment, and operator controls, see the
[Aiogram migration guide](telegram-aiogram.md).

## Configuration

Open **Admin → Settings → Built-in Bot Commands** (`/admin/settings/commands/builtins`).

COA intake requires an active, linked GTM account and uses the existing analysis
queue. Quick submissions go to administrator review. GTM admins can publish
their own result drafts from the editor.

- Sending `/submitcoa` without a source produces a prompt with **New result** and
  **Update existing result**. To use quick submission, choose Telegram’s **Reply**
  in the same chat/topic and send a PDF, image, HTTP/HTTPS
  link, or both a file and a link. Prompts expire in 24 hours and are consumed
  after a successful submission. A caption or Telegram hidden link is supported.
- **Update existing result** opens the Public Results tag picker and title search.
  **New result** and **Update existing result** use the same result card. Set the
  name for a new result, edit the tags, and use **Add certificate** for each PDF
  or image. Open each certificate on the card to select findings and inspect
  evidence. Analysis runs separately for each certificate.
- In a group, the editor opens as an ephemeral card in the same topic. Use the
  bot’s private reply prompt for uploads and text. Draft details stay off the
  shared group timeline. In the configured review chat, **Review draft** opens
  the complete draft for a linked GTM admin. Group review cards are ephemeral.
- **Send for review** submits all certificates and edits together. Approving an
  update keeps the public result URL and appends its certificates. An admin can
  choose an existing certificate to replace from an incoming certificate’s card.
  GTM accepts up to eight certificates per published result.
- Approve and Reject share the same review cleanup: remove the original command,
  submission reply/file, submission prompt and confirmation, and review prompts
  and user replies (including the result title). The completed review card stays.
  Failed message deletions are retried by the existing result-analysis process,
  with a bounded number of attempts and failures logged. Provider pauses do
  not consume attempts. Cleanup tracks submission and
  review chats separately and retains the actual review location if settings
  later change. No additional process or schema migration is required.
- Command submissions and automatic submissions have separate chat/topic
  settings. **Allowed /submitcoa Chat IDs / Thread IDs** govern explicit commands
  and replies to their prompts. Group commands also need **Allow /submitcoa in
  groups** enabled; blank command lists allow any group/topic when enabled.
- Enable **Automatically submit attachments and links** and set **Automatic
  submission Chat IDs** to watch selected locations without a command. Optional
  **Automatic submission Thread IDs** narrow collection to those topics; blank
  watches all topics in the automatic chat list. Both lists are independent of
  command permissions, so commands can be allowed broadly while automatic intake
  watches just one topic. The main **Enable /submitcoa** switch governs both.
  An empty automatic chat list watches nothing and never inherits command scope.
  Existing installations must configure the new automatic Chat IDs to resume
  watching; the old command allowlists are not copied. No database migration is
  needed for these new settings. Thread IDs apply within each automatic chat;
  for different topic policies per group, configure one group at a time until
  per-chat rules exist.
- Bot accounts, commands addressed to other bots, other slash commands, edited
  messages, ephemeral messages, and administrator review replies are excluded from passive intake.
  Photos/PDFs/images and HTTP/HTTPS links qualify. One message creates one COA;
  an album arrives as multiple messages and creates multiple submissions. The
  first link is used if a message contains several links.
- Temporary Telegram download failures defer the affected update without
  creating a draft or treating the attachment as invalid. Later messages in
  the same chat wait for that update; other chats can continue. A confirmed
  unsupported or oversized file is still rejected.
- Give the bot administrator access, or disable privacy mode through BotFather,
  so it receives ordinary group messages. Channel posts without an attributable
  linked user are skipped; this feature does not assign anonymous posts to an
  arbitrary GTM account.

Public-results menus default to a **300-second** timeout (configurable from 10
to 86,400 seconds). Each menu belongs to its requesting user. Close and timeout
attempt to delete both the menu and the command that opened it. Navigation does
not reset the timeout. Navigation edits are queued in order and are discarded
if the menu has closed or expired.
Even the empty-results message is tracked and expires.

Ephemeral replies default to enabled in Telegram groups/supergroups. They use
`ephemeral_message_parameters.receiver_user_id`, with the corresponding
`editEphemeralMessageText` and `deleteEphemeralMessage` methods. The bot needs
administrator access for an initial ephemeral response to a normal command.
If Telegram definitively rejects ephemeral delivery, the bot can post an ordinary public menu
in the same group/topic, with the same owner-controlled buttons, timeout, and
cleanup of the menu and initiating command. Disable the setting to always use
ordinary shared messages with owner-controlled buttons. Private chats retain
their usual private messages. A deferred or uncertain send does not trigger a
public fallback that might duplicate a private menu. Discord behavior is unchanged.

Ephemeral delivery, updates, and deletion are best-effort at the Telegram client;
Telegram may discard ephemeral messages when a client restarts. Normal group
command deletion requires administrator/delete-message permission. A failed
delete with a retryable outcome is retried up to five attempts, with a log entry
if cleanup is abandoned. Flood-control waits do not consume attempts.

## Deployment

Apply migrations before starting the updated web and worker processes:

```sh
python -m flask --app app:create_app db upgrade
```

Restart the web and shared `run-worker` processes after applying migrations and
**re-register the webhook from Telegram Config**. The worker polls cleanup
independently of analysis and does not require the analysis entitlement for
Telegram. Do not leave the legacy worker running alongside it. Expired menus
reject navigation even when cleanup is waiting for capacity. Check Telegram
Health for queue delays and permission errors.

Ownership and expiry are stored in `telegram_interactions`, so web-worker
restarts do not lose pending cleanup. Deletion work uses a short database lease
to avoid concurrent cleanup. Closed menu records are retained for one day, and
expired COA prompts are pruned. Existing menus from before this deployment retain
their legacy navigation/close behavior and have no automatic cleanup record.

Telegram references: [ephemeral messages](https://core.telegram.org/bots/api#ephemeral-messages-and-commands),
[deleteMessage permissions](https://core.telegram.org/bots/api#deletemessage),
[privacy mode](https://core.telegram.org/bots/features#privacy-mode).

## BST topic moderation

BST uses group-wide seller approval and topic-specific moderation policies.
Applicants and Telegram group admins can use B/S/T without linking GTM accounts.
Each group stores a seller by numeric Telegram user ID. See the
[5.0 B/S/T group seller guide](bst-group-sellers.md) for administration,
reputation, cooldown pools, and migration procedures.

### Setup and application links

In GTM, open **Admin > B/S/T Vendors > Add BST topic**. Enter a label, numeric
negative group Chat ID, and positive topic ID. Alternatively, a Telegram group
admin or linked GTM admin can run `/bstadmin` inside the intended group topic,
or send `/bstadmin <group_chat_id> <topic_id>` in the bot DM. New policies start
with enforcement disabled. The bot checks its Delete Messages permission when
registering a group or enabling enforcement.

Each topic has a reusable Apply to Sell link. Copy it from the GTM topic settings
into group rules or welcome messages. The `/bstadmin` topic menu can post an
onboarding card, or explicitly post and pin it; pinning also requires the bot's
Pin Messages permission. The link contains a public destination code, not an
account-link token or posting authorization. `/bst` in the topic also returns
its application button. Private group names and vendor details are not listed
to arbitrary users who open the bot.

Posting and pinning are tracked separately: a delayed pin uses the confirmed
card ID and never posts a second card. If permission is denied after posting,
restore it and pin the existing card. Background Telegram notices and private
moderation reminders require prior legitimate interaction with the bot. If a
user blocks the bot, they must unblock it and reopen the private conversation
before new private notices can be sent. B/S/T users who interacted only before
this upgrade may also need to reopen the bot to establish that record.

### Formal application workflow

1. Open the topic's Apply to Sell link to start or resume an application in DMs.
   No GTM login, registration, or account linking is required.
2. The bot captures Telegram ID and asks for vendor name, email, vendor
   guarantees, dispute resolution contact, and dispute resolution process.
   Drafts are saved. Reopening the link resumes the draft or displays its status,
   rather than creating duplicate applications.
3. Review the answers, edit any field, optionally complete required email
   verification, and submit for review. Full answers remain accessible through
   **View complete application**, including answers longer than a menu summary.
4. Use `/bst` to return to applications and decisions. The applicant receives
   decision notifications in Telegram; a blocked DM does not undo the decision.

**Request changes** returns the same application to the applicant for revision.
**Denied** applications may also be revised and resubmitted. Both actions require
an applicant-visible reason. Drafts and applications awaiting applicant changes
are not pending admin work. **Revoked** approval can only be restored by an admin,
with a reason; reopening the link or resubmitting cannot bypass revocation.

An approved vendor may propose profile changes. Their previously approved
information and posting permission stay active while the changes are edited or
reviewed. Approval replaces the active profile. Denial or a change request leaves
the previous approved profile intact. The GTM review page shows both profiles;
Telegram reviewers can open **Full application / Approved profile** to compare.

### Email verification and admin-created vendors

Each topic independently controls **Require verified vendor email**. Disabled
means syntax validation only. Enabled means applicants must verify before
submitting, and posting requires a verified approved email.

Verification uses GTM's existing Mailjet email configuration. The bot sends a
six-digit code, expires it after 15 minutes, allows at most five attempts per
code, and limits resending to once per minute per application. Only a salted hash
is stored. Enter the code in the bot DM; verification does not create a GTM
account. Failed mail delivery produces an actionable error instead of marking
the address verified.

Admins can **Create and approve vendor** from GTM or `/bstadmin`, supplying the
numeric Telegram ID and required vendor information before that user applies.
An existing record must be managed rather than overwritten. If verification is
required, the preapproval is recorded immediately but posting remains blocked
until the vendor opens `/bst` and verifies their email. Admin creation cannot
silently bypass the configured email requirement. Turning verification on for
an existing topic similarly requires previously unverified vendors to verify.
Changing an email in a proposed profile does not invalidate a previously verified
approved email while that proposed change awaits review.

### Admin review, notification, and permissions

Pending BST applications appear in the **same Admin Action Queue table** as join
requests, payment reports, and result-analysis work. All types share sorting,
search, pagination, and an item-type filter. The test-status filter applies to
join/payment rows; it does not hide BST applications. Join-request checkboxes and
bulk approval/denial remain limited to join requests. The BST review page retains
queue filters and page when returning after a decision.

The dedicated B/S/T menu supports topic configuration, application review,
approved vendor management, preapproval, revocation, and restoration. It is a
management view of the same records, not a second required inbox.

In Telegram, `/bstadmin` offers those same actions in DMs. All current admins and
owners of the relevant group qualify automatically, without a GTM link. The bot
rechecks group authority on every management action. Linked, active GTM admins
also qualify. Group-derived authority is scoped to the relevant group and never
grants general GTM website administrator access. Vendor/application details are
only displayed privately to the applicant or authorized reviewers.

On submission, linked active GTM admins and Telegram group admins with linked,
active GTM profiles receive notifications through their configured GTM
notification channel, with the existing email fallback. Group admins do not
need a GTM administrator role to use their linked profile's notification channel.
Unlinked Telegram group admins receive no automatic notification; they find
pending applications in `/bstadmin`. No separate review chat or broadcast to all
group admins is required. Recipient authority is checked again before delivery.
Notifications are durable and retried up to five times
inside the existing process. Only one decision can succeed for a particular
application revision; stale cards/forms must be reopened. Decisions and submitted
profiles are retained in the audit history with the actor's Telegram/GTM identity.

### Topic content rules and enforcement

Configure these options independently per topic:

| Setting | Initial value |
| --- | --- |
| Text-only listings | Allowed |
| Photos | Allowed |
| Image documents | Disallowed |
| Captions | Allowed |
| Photo albums | Allowed |
| Links | Disallowed |
| Require an image | Off |
| Require captions on image listings/albums | Off |
| Forwarded listings | Disallowed |
| Verified email | Not required |
| Exempt ordinary replies | Off |
| Treat only image or album submissions as listings | Off |

Dependent settings are validated: requiring an image needs an allowed image
format; requiring captions needs captions and an image format; albums need
photos. Image documents are checked from downloaded bytes rather than trusting
their filename or MIME type. Videos, audio, stickers, other files, and unsupported
media are removed. Album caption requirements apply across the whole album,
not independently to its uncaptained fragments. Album state is briefly buffered
and retained for one day to support moderation of caption edits.

With default topic settings, buyer replies and human admin listings require
seller approval. Review and configuration permissions confer administrative
access. Posting requires a separate approval and compliance with the target
topic’s rules. Anonymous posts cannot use an individual seller’s approval.
The bot’s notices, Telegram service events, and recognized built-in bot commands
are excluded from listing allowances.

Both new and edited posts are checked. Edited updates never replay application,
COA, or other state-changing commands. Re-register the Telegram webhook after
upgrading so Telegram delivers edited-message updates.

After a successful removal, the user gets a reason and application button. If
DMs are unavailable, the bot posts a temporary topic notice. Reminders are limited
to once per user/topic per five minutes and topic notices expire after 60 seconds.
Failed deletion is logged and retried; the bot does not claim successful removal
when deletion failed. Retries are bounded to five maintenance attempts.

### Existing infrastructure and deployment

No extra hosting component, worker process, scheduler, or email service is added.
Apply the migrations and restart the web process and existing application
worker. The worker performs notification delivery, album evaluation, native tag
updates, and deferred deletion and notice cleanup. Telegram permissions and
network availability determine whether a removal succeeds. Disabling a topic
stops its enforcement. Revoking a seller removes approval across the group and
preserves the decision history.

Telegram references: [deep linking](https://core.telegram.org/bots/features#deep-linking),
[getChatMember](https://core.telegram.org/bots/api#getchatmember), and
[message deletion](https://core.telegram.org/bots/api#deletemessage).
