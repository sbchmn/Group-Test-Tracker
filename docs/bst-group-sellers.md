# B/S/T group seller approvals in GTM 5.0

Each GTM instance stores its own Telegram groups. Within an instance, a seller has one record per Telegram group and numeric Telegram user ID. The original topic remains attached to the seller record as application provenance. Posting uses the target topic’s rules and verification requirement. A Telegram move updates the group’s chat ID and preserves its internal identity.

```mermaid
erDiagram
    BST_GROUP ||--o{ BST_TOPIC : configures
    BST_GROUP ||--o{ BST_VENDOR : approves
    BST_GROUP ||--o{ BST_COOLDOWN_POOL : defines
    BST_COOLDOWN_POOL o|--o{ BST_TOPIC : covers
    BST_COOLDOWN_POOL ||--o{ BST_COOLDOWN_DEPARTURE : retains
    BST_TOPIC ||--o{ BST_COOLDOWN_DEPARTURE : leaves
    BST_VENDOR ||--o{ BST_POSTING : reserves
    BST_VENDOR ||--o{ BST_VOUCH : receives
```

## Setup and moderation

1. Add a selling location from B/S/T Vendors or run `/bstsetup` inside the target Telegram group or topic. Both paths save a disabled draft. Review the saved policy and confirm activation when ready: the tenant bot must have Delete Messages permission. Web configuration uses location 0 for ordinary groups, 1 for General, and the Telegram topic ID for other forum topics.
2. Choose formal application or direct administrator approval under **Group seller approval**. Formal applications use the existing fields, review queue, and email verification. With direct approval, an administrator can approve a numeric Telegram user ID with no application. Topic-specific email requirements still apply.
3. Assign the topic to a cooldown pool if needed. A single assigned topic gets an independent allowance. All topics assigned to the same pool share its allowance. A pool accepts 1–100 qualifying listings per rolling window of 1–43,200 minutes. Preview the current and proposed rules and affected locations in web administration or Telegram before confirming. Reopen the preview if the configuration changed. Listing decisions and album fragment state remain available for edit idempotency. Legacy messages with no stored decision are evaluated when they first qualify after upgrade.
4. Suspend a seller from their web detail page or Telegram administrator card using an optional duration in hours. Both paths require a reason. Each suspension has its own entry. Lift the selected entry from the seller record or Telegram card. Other active entries continue to apply, and expiration is evaluated during eligibility checks.

Telegram owners and administrators inherit B/S/T permissions from their current group role. Active GTM administrators can manage configured groups in their own instance. Delegates have individual permissions or a predefined role. Grants apply to one group. Earlier topic and seller grants expand into their prior capabilities. A delegate with grant authority can only modify grants within their own permissions. Significant actions record the authority used.

```mermaid
flowchart LR
    Native[Current Telegram owner or administrator] --> Group[Associated Telegram group in this GTM instance]
    Instance[Active GTM administrator, signed in or securely linked] --> Group
    Delegate[Current group member with a B/S/T grant] --> Permission[Granted permission in this group]
    Permission --> Group
    Group --> Action[Shared B/S/T service checks permission at execution]
```

Reply to an approved seller’s message in an enabled topic with `/vouch`, then confirm privately in the bot. The bot verifies the voucher’s current group membership when recording the endorsement. Reopen the link to withdraw an active endorsement. Administrators can invalidate active vouches with a private reason from the seller detail page. Vouches are unique per seller and voucher. The default levels begin at 0, 5, 15, 30, and 50 active vouches.

On a topic settings page, edit the group’s reputation thresholds, names, emoji, and native tag text under **Group reputation**. Enable synchronization only after granting the bot **Manage Tags** in Telegram. The existing worker updates sellers in batches, preserves unrelated tags, and uses the configured rank when a suspension ends. Telegram permits these tags only on regular group or supergroup members and limits the tag to 16 characters without emoji. Review the existing Telegram delivery log if updates are delayed. [Telegram Bot API](https://core.telegram.org/bots/api#setchatmembertag)

Use **Native member tags** in Telegram administration to inspect synchronization states or request a resync. The default conflict policy preserves manually assigned tags. Administrators can explicitly allow replacement when applying a managed tag. Integration health distinguishes verified rights, missing rights, and checks that could not be completed. Temporary API deferrals during permission checks are retried; a confirmed missing permission requires configuration or operator recovery.

After assigning a cooldown pool, use **Cooldown benefits by reputation level** to increase the listing count or shorten the window for a rank. Allowances apply to the whole pool. A seller still needs current approval and must meet the topic’s listing rules. Under **Posting rules**, select either ordinary-reply exemptions or image-only classification where those match the community’s discussion rules.

For example, Regular and Gear can share one listing per 24 hours while 3D Print has an independent 12-hour allowance. If Gear leaves Regular's pool, a seller's existing Gear listing still consumes capacity in Regular until it ages out. If Gear joins another pool, its recent listings also count there under the destination policy. New posts in Gear after the move do not affect Regular. Returning to a pool does not count a listing twice, and reassigning a topic never clears posting history.

Sellers can open **My Posting Cooldowns** or use `/cooldown` in their selling location to see the effective allowance and next eligible time privately. The calculator uses the reservation policy without adding a listing.

On a seller record, use **Seller posting allowance** for a temporary override or an audited reset. A reset starts a fresh usage window for the selected pool while retaining the listing history.

Enable the directory and leaderboard separately under **Marketplace visibility**. In an enabled selling topic, use `/bst` and open **Marketplace**. The bot verifies membership before showing active sellers. The leaderboard sorts by active vouch count and uses seller record ID to break ties. Administrators can opt in to active strike counts on public profiles.

With a configured public GTM URL, **Open marketplace on the web** takes members from Telegram to the same group directory, leaderboard, and seller profiles. The web view requires signing in with a linked Telegram account and verifies current group membership on each request. The web profile sends members back to Telegram to vouch or report. A GTM account is still not required for either action in Telegram.

Use **Report privately** from a seller profile, or reply to a seller with `/report`. Members who have not started the bot can use the temporary continuation to open their private chat. Select a category, add a description and optional evidence reference, then review and confirm. Nothing is submitted until confirmation. In web administration, the seller detail page contains reports, warnings, and strikes. Report submission sends administrators a generic notice. The report text and reporter identity stay in the administrative view.

## Applications and review alerts

Applicants can resume a draft from any configured selling topic in their group. The application card shows their progress and current posting approval. Use **Withdraw to edit** to take a pending application out of the review queue. The draft and any approved profile remain available. After approval, **Where can I post?** shows each location’s requirements and next eligible posting time.

In **Pending applications**, reviewers see submissions in queue order and can open the submitted answers and approved profile. The same submitted questions and answers appear in the web Action Queue. Reviewers can preview the applicant message, confirm a decision, and move to the next pending application in the group.

Use **Review alerts** in the group’s Telegram Administration Center to choose immediate alerts, an hourly digest, or off. You can also set one overdue reminder for new submissions after 24 or 72 hours. Telegram-only reviewers can opt in after starting the bot. Linked reviewers receive alerts through their preferred GTM channel. Telegram DMs require a recorded private interaction with the current bot. An unavailable Telegram DM can fall back to the reviewer’s GTM email. Decisions and submitted applications remain available from the bot menus and eligible web views.

## Testing on staging

Use a staging instance with its own database, Telegram bot, and disposable forum supergroup. Do not copy production bot credentials or register a webhook over the production bot. Use a second group to verify isolation. Leave automatic enforcement off until the setup and permissions checks pass.

From the repository root, with the test instance's `DATABASE_URL` and `SECRET_KEY` set in both terminals:

```powershell
# Web terminal
.\.venv\Scripts\python.exe -m flask --app app:create_app db upgrade head
.\.venv\Scripts\python.exe -m flask --app app:create_app db current
.\.venv\Scripts\python.exe -m flask --app app:create_app run --host 127.0.0.1 --port 5000

# Worker terminal
.\.venv\Scripts\python.exe -m flask --app app:create_app run-worker
```

The migration head is `06f849ac2c31`. To create the first local administrator, pass `--username`, `--email`, and `--password` to `flask --app app:create_app create-admin` in the same environment. Use a disposable test-only credential. The local Flask server is for local checks only. Live Telegram validation needs the staging instance's public HTTPS URL and verified webhook ownership.

1. In **B/S/T Vendors**, add two locations in the staging group. In Telegram, repeat the setup check as the native owner and a native admin. Confirm that an active GTM administrator without a native role can manage the associated group. Grant a reviewer role, revoke it, and verify that an old reviewer button no longer works.
2. Approve a formal application from the mixed queue. Use direct approval for another seller. Verify one group approval covers both selling locations and neither approval carries into the second group.
3. Assign both locations to a shared pool with one listing per hour. Post an album and verify it uses one slot. Post in the other location and verify rejection. Move a location to a new pool via the preview; verify recent listings still count in the pool it left.
4. Vouch in Telegram with an unlinked ordinary member. Verify a repeated vouch does not add another count. Toggle the directory and leaderboard independently. With a linked member, open the marketplace on the web and confirm it denies access after that member leaves the group.
5. Grant the bot **Manage Tags**. Suspend a seller and verify the tag and posting eligibility; reinstate them and verify the current reputation tag returns. Check that the worker reports missing permissions if the bot loses Manage Tags.
6. File a report from an account that has never started the bot. Verify the public continuation contains no report details, cancellation creates no report, and confirmation adds one private report to the seller record. Review **Group integration health** and the general worker status.

For browser testing without a live Telegram bot, run `.\.venv\Scripts\python.exe tests\browser\bst_workflow.py`. It starts a disposable local instance and mocks Telegram.

## Upgrade and rollback

Back up the tenant database and stop the old web and worker processes during the schema upgrade. For topic-scoped predecessor data, run `flask preview-bst-migration` to list duplicate legacy record IDs and expected conflicts. Run `flask db upgrade` to apply the group migration and the review preferences revision `06f849ac2c31`. Start the web and general worker after migration succeeds. Update the existing Telegram webhook registration to include membership observations when using tenure rules.

The migration consolidates legacy records across topics in the same chat. Consistent duplicates retain their approval. Conflicting records enter the existing action queue with posting withheld pending review. Each consolidated source record is preserved in a migration snapshot, and existing event and notice relationships retain their history. Review snapshots in the seller detail page before deciding a migrated case. Verification challenges on consolidated records expire during migration. Sellers can request a fresh challenge in Telegram.

If the migration detects both the original and replacement chat as configured groups during a later Telegram chat move, the application logs a group configuration conflict. Back up the database and have an operator reconcile the two group records before relying on moderation in the replacement chat.

Use the pre-upgrade backup to roll back a database with consolidated records or new B/S/T configuration or moderation data. The cooldown migration does not reconstruct departures predating the upgrade, and refuses downgrade once a topic has left a pool. Restoring the backup also restores its data cutoff. A direct Alembic downgrade is available only before changes that require the newer schema. Validate production-engine upgrades on a staging copy before rollout.

## Troubleshooting

| Symptom | Checks and recovery |
| --- | --- |
| Group setup fails | Confirm the bot identity and its Delete Messages permission in the target chat. Verify the configured webhook belongs to this GTM instance. |
| An administrator loses access | Verify the current Telegram group role, active linked GTM administrator account, or group delegate grant. Reopen the bot menu after changes. |
| A delegate can open the community but cannot act | In the location's delegated-administrator settings, compare the selected grant with the attempted action and verify the delegate still belongs to the group. Inspect the group audit for grant changes; don't grant a broader role just to recover the menu. |
| A seller can post in one topic only | Compare the target topic’s email and content rules. Check group suspension, migration history, and current approval in B/S/T Vendors. |
| A shared cooldown looks inconsistent | Review pool assignments, the seller's current rank and overrides, and recent `cooldown_configure` audit entries. The old pool still accounts for postings through a departure until the applicable window expires. Check whether the message qualified or was part of an album before issuing a reset. |
| A seller's rank or directory position is unexpected | Verify the correct group, directory and leaderboard visibility, active seller status, and valid vouches in the seller record. Withdrawn or invalidated vouches do not count. Equal counts are ordered by seller record ID. |
| A native tag is delayed | Check the bot’s Manage Tags permission, seller membership status, Telegram delivery log, and the application worker heartbeat. An unrelated manually set tag remains in place. |
| A Suspended tag persists after an expiration | Verify other active suspensions and the worker heartbeat. Review pending tag updates and manual tag conflicts in Integration health. After resolving the reported cause, request a resync; do not lift an unrelated restriction. |
| A private report has no notification | Open the seller record to check whether the report arrived. Confirm the administrator’s account and configured notification channel. |
| A listing remains visible after a moderation attempt | Check failed deletions in the group's Integration health screen and look for the `bst: deletion failed` or `bst: deletion abandoned` category in the delivery log. Restore Delete Messages permission if missing, then queue a bounded retry for eligible failures. Have a native administrator handle messages Telegram can no longer delete through the bot. |
| B/S/T work stalls | Check **Bot Integrations → Background processing**, Telegram webhook ownership, and pending operations in the group's Integration health. Restore ownership or the general worker before retrying. Don't deploy a second B/S/T worker or disable authorization to drain a queue. |
| Migration flags a conflict | Open Previous topic records on the seller detail page. Review original application and approval decisions, then resolve the seller through the action queue. |

## Implementation coverage

| Requirement | Implementation | Verification |
| --- | --- | --- |
| Version 5.0 | `app/version.py` | Version page regression in `tests/test_security.py` |
| Group-wide approvals and topic rules | `app/bst_service.py`, `app/bst_moderation.py`, `app/bst_web.py` | Group and topic isolation tests in `tests/test_bst.py` |
| Existing seller migration and chat moves | `migrations/versions/8bc2d49e1f30_group_scoped_bst_sellers.py`, `app/telegram_migration.py` | Conflict, upgrade, rollback, and chat-move tests |
| Vouches and default reputation levels | `app/bst_reputation.py`, `app/bst_bot.py` | Membership, duplication, withdrawal, and audit regression |
| Posting allowances | `app/bst_cooldowns.py`, `app/bst_moderation.py`, `ca1c55ce78df` | Shared and independent pool tests, reassignment without quota refunds, stale previews, and concurrent reservation checks |
| Suspension | `app/bst_service.py`, Telegram and web seller actions | Group-wide eligibility and expiry regression |
| Delegated administration | `app/bst_service.py`, `app/bst_bot.py`, `app/bst_web.py` | Separate permission, group scope, and revocation tests |
| Reputation configuration and native tags | `app/bst_reputation.py`, `app/bst_tags.py`, `app/telegram_worker.py` | Mocked rank, suspension, reinstatement, and manual-tag preservation; live Telegram validation pending |
| Directory and leaderboard | `app/bst_reputation.py`, `app/bst_bot.py` | Independent settings, search, and group boundary tests |
| Reports, warnings, and strikes | `app/bst_seller_moderation.py`, `app/bst_bot.py`, `app/bst_web.py` | Membership, duplicate reports, moderator authorization, and notification privacy checks |

## Local workload check

A file-backed SQLite run processed 1,000 sequential listing attempts by 200 sellers across three topics sharing a pool. It accepted 600 and rejected 400 in 23.94 seconds. The database grew by 168 KiB and the Python process’s resident memory grew by 0.42 MiB over the measured interval. A separate SQLite check started eight concurrent attempts for one seller and accepted exactly one. Both checks exercised reservation and commit with zero Telegram API calls. Production database and sustained worker load measurements remain open.

The [B/S/T conformance matrix](bst-conformance.md) tracks implementation coverage, verification runs, staging gaps, and remaining product behavior.
