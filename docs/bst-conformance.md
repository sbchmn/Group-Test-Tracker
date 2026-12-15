# B/S/T 5.0 conformance

This matrix uses the 53 numbered sections of the approved B/S/T specification. The corrective changes build on `Test-Updates` at `7f5eaea6924b1e674c8d937d6e30228c760ebce1`. Approval, moderation, and reputation stay within the configured Telegram group and tenant database. Aiogram and the existing general worker continue to handle delivery and maintenance.

**B** refers to `tests/test_bst.py`, **M** to `tests/test_schema_migration.py`, **T** to the Telegram transport, interaction, and queue suites, and **W** to `tests/browser/bst_workflow.py`. The evidence column names the local paths exercised. See the validation record below for results and blocked staging checks.

| § | Requirement | Implementation | Evidence and remaining limitations |
|---:|---|---|---|
| 1 | Project objective | `app/bst_*.py`, existing worker | B, M, T, W. Staging acceptance remains open. |
| 2 | Finalized product decisions | `bst_service.py`, `bst_bot.py`, `bst_reputation.py` | B covers group-scoped approval, independent reputation and visibility, and administrator sources. Live tenant checks remain open. |
| 3 | Architecture review | Existing `telegram_*` and `bst_*` services and migrations | The reviewed commit and app worker were inspected. The installed Aiogram 3.34.0 supports the integrated tag operation. |
| 4 | Preserve existing functionality | Existing application, onboarding, notices, mixed queue, and worker paths | B, T, W and the regression suite. |
| 5 | Group-wide architecture | `BSTGroup`, `BSTVendor`, composite location and posting keys | B and M cover topic reuse, separate groups, and preserved legacy seller IDs. A dual-configured chat migration still requires operator reconciliation. |
| 6 | Administrative authorization | `bst_service.authorization` and `require_manager` | B exercises native admin, linked GTM admin, delegation, and revoked access. Live ownership/association checks remain open. |
| 7 | Roles and granular permissions | `DELEGATED_PERMISSIONS`, `ROLES`, audited service checks | B covers reviewer versus auditor and group-scoped revocation. Existing `topics` and `sellers` grants expand on read. |
| 8 | Setup wizard | `/bstsetup` and web B/S/T Vendors both save disabled locations and require explicit, versioned activation | B covers resume, stale setup rejection and permission revalidation. W walks through draft creation, policy setup and activation. Optional settings remain available after setup. |
| 9 | Multiple selling locations | `message_location`, `save_topic`, locations menu | B exercises forum, General, ordinary groups, and isolation. Live General-topic delivery remains open. |
| 10 | Approval models | `set_approval_mode`, `preapprove`, `bst_applications.py` | B and W cover formal and simple modes. |
| 11 | Seller lifecycle | `submit`, `decide`, `BSTSuspension` | B covers approval, conflict review, revocation, reinstatement and independent overlapping restrictions. |
| 12 | Formal application UX | Configurable questions, versioned rules acknowledgment and review draft | B covers prior application flows and review of an earlier submitted definition. End-to-end staging remains open. |
| 13 | Community vouches | `record_vouch`, `vouch_card`, marketplace profile | B covers membership, confirmation state, withdrawal and invalidation boundaries. |
| 14 | Vouch eligibility and abuse controls | `observe_member`, rolling issuance limits and review indicators | B covers observed tenure, leave/rejoin and limits. Additional pattern review and live observation validation remain open. |
| 15 | Reputation levels | `bst_reputation.levels`, `current_level` | B covers default ranks, custom thresholds and active-vouch counts. |
| 16 | Rank posting benefits | `configure_rank_benefits`, `posting_eligibility` | B covers pool-scoped benefits, restriction priority and overrides. |
| 17 | Native member tags | `bst_tags.py`, typed Aiogram transport, admin resync | B mocks assignment, suspension, reinstatement, manual tag preservation, and durable retries when a bot permission check is rate-limited. Telegram permissions and actual member-tag behavior need staging. |
| 18 | Seller profiles | Shared `seller_profile` projection for Telegram and member-facing web | B covers current membership, cross-group lookups, and private-field exclusion. W exercises profile layout and the journey from search to a seller. |
| 19 | Seller directory | Shared `marketplace_sellers` query for Telegram and member-facing web | B covers search and group isolation. Telegram can filter by rank or eligibility in the current location. Cross-location filter journeys have not been staged. |
| 20 | Leaderboard | `marketplace_sellers` leaderboard order | Independent visibility and stable seller-ID tie breaks. Full ranking journey remains open. |
| 21 | Public strike visibility | Group visibility setting with active counts and separately approved summaries | Public profiles use the dedicated summary field. Private reasons and evidence stay in administration. |
| 22 | Listing classification | `bst_moderation.moderate` and `content` | B covers reply/image exemptions, strict rules, and anonymous/channel senders. A topic can opt to exempt currently verified named Telegram administrators. |
| 23 | Posting cooldowns | `bst_cooldowns.posting_eligibility`, locked `reserve` | B covers idempotency, shared quotas, ranked allowances and overrides. PostgreSQL and MySQL tests also check that exactly one of four concurrent attempts uses the remaining slot after a topic move. |
| 24 | Cooldown pools | `bst_cooldowns.preview`, `bst_cooldowns.configure`, `BSTCooldownDeparture` | B covers stale previews, revoked Telegram authority, and preserved history in both pools without charging future destination posts to the former pool. W verifies a two-topic impact preview. |
| 25 | Listing moderation workflow | `bst_moderation.py`, durable rejection state and album reservations | B covers rejected edits, exempt-to-listing edits, admitted-message replay and media albums. Live deletion and out-of-order update replay remain open. |
| 26 | Posting Cooldowns interface | `/cooldown`, `cooldowns`, `cooldetail`, read-only preview | B covers the common calculation without recording usage. A full live menu journey remains open. |
| 27 | Cooldown reminders | Private/reminder links and computed next eligible time | B exercises deferred reminder behavior. Live delivery remains open. |
| 28 | Strikes and moderation | Categories, severity, expiration, evidence, reversal history, escalation and Telegram strike appeals | B exercises issue, reversal, and an appeal decision. Live moderation validation remains open. |
| 29 | Suspension and reinstatement | `BSTSuspension`, seller restriction summary and tag updates | B exercises independent overlap and lifting a selected restriction. |
| 30 | Private reports | Category, evidence, explicit preview and confirmation, structured resolution, request/response, scoped notification | B covers identity, privacy, and mocked first-time recovery through confirmation. Live Telegram recovery and optional moderation linkage require staging. |
| 31 | Telegram UX standards | Menus, confirmation prompts and queued navigation edits | Selected menu edits retain the existing response queue. Comprehensive Telegram UX walkthrough remains open. |
| 32 | Community selection | Private Marketplace and Administration centers | Selects from owned or observed communities and rechecks membership. Operator pagination for very large tenant group inventories remains partial. |
| 33 | Member Marketplace Center | `marketplace`, contextual `/bst` deep links | Application, cooldowns, directory and leaderboard are reachable from the center. Full staged journey remains open. |
| 34 | Seller profile and reputation | `marketprofile`, `rephistory` | Shows progression and private history without voucher IDs. Full public profile customization remains open. |
| 35 | Telegram Administration Center | `admin_card`, scoped settings and report menus | Triggered settings independently enforce their permission. Live end-to-end administration remains open. |
| 36 | Seller management workflow | Approval, discipline, report, suspension, vouch review, appeal, and audit views | B covers core transitions. The full Telegram administrative journey remains open. |
| 37 | Topic and cooldown configuration | Listing settings, pool assignment, shared policy previews, rank benefits and Telegram/web seller overrides | B and W exercise setup and quota paths. Telegram verification is mocked; live seller-override and pool-edit journeys still need staging. |
| 38 | Contextual Telegram commands | `/bstsetup`, `/cooldown`, `/bst`, `/bstadmin`, `/vouch`, `/report`, `/reports` | B covers mocked callbacks and command compatibility. Live command/menu behavior remains open. |
| 39 | Web administration | `bst_web.py` and `templates/admin/bst/` | W exercises admin navigation, forms, and responsive layouts. |
| 40 | Database design | Separate group/topic/seller, suspension and membership observation, composite posting foreign keys | SQLite tests reject a cross-group posting. The migrations also applied on disposable MySQL and PostgreSQL. |
| 41 | Existing data migration | `8bc2d49e1f30`, `a70dc6f826e2`, `ca1c55ce78df` | SQLite, PostgreSQL and MySQL tests cover predecessor conflict preservation, rollback, re-upgrade, and legacy grants, tag state, suspensions and notices. The opt-in database test also checks that rollback refuses to discard recorded cooldown departures. |
| 42 | Security and isolation | Group-checked callbacks, source-scoped audit and authorization checks on deferred actions | B, M and T. SaaS staging acceptance remains open. |
| 43 | Aiogram and worker | Existing typed dispatcher, response and maintenance services | T covers existing ownership, queue and transport safeguards. `chat_member` is added to the configured webhook event set. |
| 44 | Operational health | `bst_health.py`, group health screens and recovery | Pending/failed actions, expiring restrictions and conflict counts are exposed. Missing Delete Messages and Manage Tags rights are distinguished from unverified checks. Full authorization-failure metrics and sustained reconciliation diagnostics remain open. |
| 45 | Privacy and marketplace safety | Private report storage and generic notices, member verification, scoped outputs | B verifies sensitive report text is omitted from notices. No staging moderation records were inspected. |
| 46 | Automated tests | B, M, T and regression suite | See the validation record. |
| 47 | Telegram UX acceptance | Mocked bot flows in B and T | Live staged walkthroughs, device checks, and remaining Telegram flows are outstanding. |
| 48 | Resource efficiency | Shared worker, bounded maintenance, indexed posting lookups | The local workload measured CPU, memory growth, statements and connections. Sustained deployment-size worker measurements remain open. |
| 49 | Documentation | This matrix and `docs/bst-group-sellers.md` | Local upgrade and operational notes added. |
| 50 | Runbooks | Operations guide and health screen | Covers permission, migration, cooldown, report, and tag recovery. Production verification remains open. |
| 51 | Deliverables | Branch working tree, migrations, tests and docs | This is a corrective implementation, with staged and remaining UI deliverables itemized above. |
| 52 | Final acceptance | Verification in B, M, T and W | Full conformance is open. |
| 53 | Execution standards | Existing services and tenant worker retained | No production migration or live Telegram action was performed. |

## Test handoff

- Follow [Testing on staging](bst-group-sellers.md#testing-on-staging) for fresh setup and the live Telegram acceptance checklist.
- A fresh disposable SQLite database upgraded to `ca1c55ce78df`; the login endpoint returned HTTP 200 and one general worker cycle exited successfully.
- The broad regression run passed 660 tests and 61 subtests, with one opt-in database test skipped (`python -m pytest -p no:aiogram -q tests --disable-warnings --tb=short`). This run started before the final web activation and report confirmation changes; the focused run below covered both.
- The final focused B/S/T, schema migration, Telegram transport and queue, and worker run passed 118 tests and eight subtests.
- Chrome passed the mocked web workflow, including the saved draft, explicit activation, member directory, and profile. Seven pages were checked at four viewport widths (28 responsive views).

## Cooldown and tag-permission validation

- Starting-worktree regression run (`python -m pytest -q tests --disable-warnings --tb=short`): 653 passed, 1 opt-in database test skipped, and 59 subtests passed. The database test was run separately on both disposable engines.
- After the cooldown change, the full suite passed 656 tests and 59 subtests, with the same opt-in skip. The subsequent tag-permission changes were covered by the focused regression run below.
- The new regression reproduced a refund in the former pool before the fix. Afterward, the focused tests passed for history in both pools, stale previews, and a revoked Telegram administrator.
- A mocked Telegram 429 during either identity or membership verification reproduced a discarded native tag update. The worker now retains the retry deadline and records a synchronization timestamp only on success.
- The focused B/S/T, schema migration, notification, and general worker regression run passed 173 tests and 10 subtests.
- Chrome passed the administrative browser workflow with the Telegram API mocked, including a preview identifying both affected topics and the existing 20 responsive views.
- The opt-in database test passed on disposable PostgreSQL 15 and MySQL 8.4. It upgraded, rolled back before new data existed, and upgraded again. After moving a topic, it accepted one of four concurrent attempts for the remaining slot in the former pool and refused a downgrade that would lose departure state.
- A file-backed SQLite check processed 240 attempts by 80 sellers in three topics, with one reassignment and no Telegram API calls. It accepted 80, took 8.60 seconds wall time and 1.64 seconds process CPU, executed 2,651 statements, and peaked at one connection. Data grew by 44 KiB and resident memory by 0.62 MiB. This is a local reservation-path measurement, not sustained worker or production capacity testing.

## Earlier validation record

- Focused B/S/T, SQLite migrations, worker, and Telegram suites passed 139 tests and six subtests. A separate run after adding the application deep-link membership check passed 66 tests and six subtests, including the webhook registration expectation for membership updates.
- `tests/test_bst_database_conformance.py` passed against PostgreSQL 15.6 and MySQL 8.4.11 in separate disposable, loopback-only containers. It ran the legacy, group-scoped, and corrective revisions, rolled back the corrective revision, and reapplied it with a representative predecessor grant, suspension and tag. The test requires an empty loopback database named `bst_test` and an explicit `GTM_BST_TEST_DATABASE` value.
- Eight simultaneous listing attempts against one available shared-pool slot produced one acceptance on each of SQLite, PostgreSQL and MySQL. The local SQLite sequential run processed 240 attempts by 80 sellers across three topics. It accepted 80 in 12.99 seconds wall time and consumed 2.69 seconds of process CPU. It executed 2,400 database statements, added 44 KiB of data and 0.32 MiB of resident process memory, and peaked at one connection sequentially and eight connections during the race. This workload exercised reservations and commits without Telegram API calls.
- Edge passed the browser workflow with a mocked Telegram API, including setup settings, role grants, application definition, group health, the mixed queue, preapproval, and 20 responsive views. Edge kept its test profile open during cleanup. Authorized live Telegram and SaaS staging validation, DigitalOcean deployment validation, and sustained worker-load measurements remain outstanding.

Telegram documents member-tag permissions and the supported membership update types. [Telegram Bot API](https://core.telegram.org/bots/api#setchatmembertag) [Aiogram SetChatMemberTag](https://docs.aiogram.dev/en/latest/api/methods/set_chat_member_tag.html)
