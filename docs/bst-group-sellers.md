# B/S/T group seller approvals in GTM 5.0

Each GTM instance stores its own Telegram groups. Within an instance, a seller has one record per Telegram group and numeric Telegram user ID. The original topic remains attached to the seller record as application provenance. Posting uses the target topic’s rules and verification requirement. A Telegram move updates the group’s chat ID and preserves its internal identity.

```mermaid
erDiagram
    BST_GROUP ||--o{ BST_TOPIC : configures
    BST_GROUP ||--o{ BST_VENDOR : approves
    BST_GROUP ||--o{ BST_COOLDOWN_POOL : defines
    BST_COOLDOWN_POOL o|--o{ BST_TOPIC : covers
    BST_VENDOR ||--o{ BST_POSTING : reserves
    BST_VENDOR ||--o{ BST_VOUCH : receives
```

## Setup and moderation

1. Add a topic from B/S/T Vendors or run `/bstadmin` inside the target forum topic. The tenant bot needs Delete Messages permission to register a new group or enforce topic rules. GTM administrators can configure the tenant bot’s groups from the web; Telegram owners and administrators can configure their own groups through the bot.
2. Choose formal application or direct administrator approval under **Group seller approval**. Formal applications use the existing fields, review queue, and email verification. With direct approval, an administrator can approve a numeric Telegram user ID with no application. Topic-specific email requirements still apply.
3. Assign the topic to a cooldown pool if needed. A single assigned topic gets an independent allowance. All topics assigned to the same pool share its allowance. A pool accepts 1–100 qualifying listings per rolling window of 1–43,200 minutes. Changes use the posting history of the topics currently assigned to the pool. History is kept for up to 30 days, and pre-upgrade posts have no reservation history.
4. Suspend a seller from their web detail page using an optional duration in hours, or from their Telegram administrator card for an indefinite suspension. Both paths require a reason. The expiration time is enforced on the next eligibility check. Lifting a suspension preserves the existing approval state.

Telegram owners and administrators inherit B/S/T permissions from their current group role. Active GTM administrators can manage configured groups in their own instance. Either can grant a Telegram member topic configuration permission, seller management permission, or both. A grant applies to one group. The bot checks current membership and grant permissions when the member acts.

Reply to an approved seller’s message in an enabled topic with `/vouch`, then confirm privately in the bot. The bot verifies the voucher’s current group membership when recording the endorsement. Reopen the link to withdraw an active endorsement. Administrators can invalidate active vouches with a private reason from the seller detail page. Vouches are unique per seller and voucher. The default levels begin at 0, 5, 15, 30, and 50 active vouches.

On a topic settings page, edit the group’s reputation thresholds, names, emoji, and native tag text under **Group reputation**. Enable synchronization only after granting the bot **Manage Tags** in Telegram. The existing worker updates sellers in batches, preserves unrelated tags, and uses the configured rank when a suspension ends. Telegram permits these tags on regular group members. Review the existing Telegram delivery log if updates are delayed. [Telegram Bot API](https://core.telegram.org/bots/api#setchatmembertag)

After assigning a cooldown pool, use **Cooldown benefits by reputation level** to increase the listing count or shorten the window for a rank. Allowances apply to the whole pool. A seller still needs current approval and must meet the topic’s listing rules. Under **Posting rules**, select either ordinary-reply exemptions or image-only classification where those match the community’s discussion rules.

On a seller record, use **Seller posting allowance** for a temporary override or an audited reset. A reset starts a fresh usage window for the selected pool while retaining the listing history.

Enable the directory and leaderboard separately under **Marketplace visibility**. In an enabled selling topic, use `/bst` and open **Marketplace**. The bot verifies membership before showing active sellers. The leaderboard sorts by active vouch count and uses seller record ID to break ties. Administrators can opt in to active strike counts on public profiles.

Use **Report privately** from a seller profile to submit a report. Members who have already started the bot can also reply to a seller with `/report` and continue in their private bot chat. In web administration, the seller detail page contains reports, warnings, and strikes. Report submission sends administrators a generic notice. The report text and reporter identity stay in the administrative view.

## Upgrade and rollback

Back up the tenant database and stop the old web and worker processes during the schema upgrade. Run `flask preview-bst-migration` to list duplicate legacy record IDs and expected conflicts, then run `flask db upgrade`. Start the updated web process and existing application worker after the migration succeeds.

The migration consolidates legacy records across topics in the same chat. Consistent duplicates retain their approval. Conflicting records enter the existing action queue with posting withheld pending review. Each consolidated source record is preserved in a migration snapshot, and existing event and notice relationships retain their history. Review snapshots in the seller detail page before deciding a migrated case. Verification challenges on consolidated records expire during migration. Sellers can request a fresh challenge in Telegram.

If the migration detects both the original and replacement chat as configured groups during a later Telegram chat move, the application logs a group configuration conflict. Back up the database and have an operator reconcile the two group records before relying on moderation in the replacement chat.

Use the pre-upgrade backup to roll back a database with consolidated records or new B/S/T configuration or moderation data. Restoring that backup also restores its data cutoff. A direct Alembic downgrade is available only before those changes exist. SQLite upgrade and rollback tests cover the existing schema. Validate production-engine upgrades on a staging copy before rollout.

## Troubleshooting

| Symptom | Checks and recovery |
| --- | --- |
| Group setup fails | Confirm the bot identity and its Delete Messages permission in the target chat. Verify the configured webhook belongs to this GTM instance. |
| An administrator loses access | Verify the current Telegram group role, active linked GTM administrator account, or group delegate grant. Reopen the bot menu after changes. |
| A seller can post in one topic only | Compare the target topic’s email and content rules. Check group suspension, migration history, and current approval in B/S/T Vendors. |
| A shared cooldown looks inconsistent | Review each topic’s pool assignment and the seller’s current rank. Recent listings move with a topic’s pool assignment. Check whether the message qualified or was part of an album. |
| A native tag is delayed | Check the bot’s Manage Tags permission, seller membership status, Telegram delivery log, and the application worker heartbeat. An unrelated manually set tag remains in place. |
| A private report has no notification | Open the seller record to check whether the report arrived. Confirm the administrator’s account and configured notification channel. |
| Migration flags a conflict | Open Previous topic records on the seller detail page. Review original application and approval decisions, then resolve the seller through the action queue. |

## Implementation coverage

| Requirement | Implementation | Verification |
| --- | --- | --- |
| Version 5.0 | `app/version.py` | Version page regression in `tests/test_security.py` |
| Group-wide approvals and topic rules | `app/bst_service.py`, `app/bst_moderation.py`, `app/bst_web.py` | Group and topic isolation tests in `tests/test_bst.py` |
| Existing seller migration and chat moves | `migrations/versions/8bc2d49e1f30_group_scoped_bst_sellers.py`, `app/telegram_migration.py` | Conflict, upgrade, rollback, and chat-move tests |
| Vouches and default reputation levels | `app/bst_reputation.py`, `app/bst_bot.py` | Membership, duplication, withdrawal, and audit regression |
| Posting allowances | `app/bst_cooldowns.py`, `app/bst_moderation.py` | Shared and independent pool tests; production database contention tests pending |
| Suspension | `app/bst_service.py`, Telegram and web seller actions | Group-wide eligibility and expiry regression |
| Delegated administration | `app/bst_service.py`, `app/bst_bot.py`, `app/bst_web.py` | Separate permission, group scope, and revocation tests |
| Reputation configuration and native tags | `app/bst_reputation.py`, `app/bst_tags.py`, `app/telegram_worker.py` | Mocked rank, suspension, reinstatement, and manual-tag preservation; live Telegram validation pending |
| Directory and leaderboard | `app/bst_reputation.py`, `app/bst_bot.py` | Independent settings, search, and group boundary tests |
| Reports, warnings, and strikes | `app/bst_seller_moderation.py`, `app/bst_bot.py`, `app/bst_web.py` | Membership, duplicate reports, moderator authorization, and notification privacy checks |

## Local workload check

A file-backed SQLite run processed 1,000 sequential listing attempts by 200 sellers across three topics sharing a pool. It accepted 600 and rejected 400 in 23.94 seconds. The database grew by 168 KiB and the Python process’s resident memory grew by 0.42 MiB over the measured interval. A separate SQLite check started eight concurrent attempts for one seller and accepted exactly one. Both checks exercised reservation and commit with zero Telegram API calls. Production database and sustained worker load measurements remain open.

The specification still requires the wider setup and administration menus, observed-membership rules and abuse monitoring for vouches, and complete health diagnostics. Live Telegram behavior, SaaS tenancy acceptance, and MySQL/PostgreSQL migration validation also remain open.
