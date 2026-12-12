# Open issues: implementation plan

Reviewed November 16, 2026 against the three open GitHub issues, their bodies and
comment threads, and the local code. Each issue currently has no comments,
assignees, labels, or milestone. Priorities and effort below are recommendations,
not existing GitHub assignments or delivery promises.

Baseline: local HEAD `f5c3dbd`, plus the existing uncommitted COA review-cleanup
work. This document plans future implementation; it does not implement these
issues or change their GitHub state. Earlier local changes remain separate.

## Recommended order

| Order | Issue | Priority | Relative effort | Intended outcome |
| --- | --- | --- | --- | --- |
| 1 | [#53: notification URLs](https://github.com/sbchmn/Group-Test-Tracker/issues/53) | P1: confirmed consistency defect | Small | Every GTM-generated notification link uses the configured public address. |
| 2 | [#54: multiple result files](https://github.com/sbchmn/Group-Test-Tracker/issues/54) | P2: report workflow expansion | Large | One test/result can retain and display several named certificates. |
| 3 | [#55: test-specific managers](https://github.com/sbchmn/Group-Test-Tracker/issues/55) | P2: delegated administration | Large, with broad permission testing | An assigned member can operate one test without becoming a site administrator. |

#53 is independent and should ship first. #54 and #55 have no hard dependency,
but doing attachments first lets the manager work reuse stable file-ownership
checks. Resolve the manager permission policy before beginning #55. Use small,
reviewable changes within each issue; these are not one combined release.

All three should use the existing web application, database, storage, mail/bot
delivery, and result-analysis process. No additional paid worker, scheduler,
Redis service, or external document-processing service is proposed.

## Issue #53: consistently use the public application address

### Findings from current code

This is a confirmed code-path inconsistency, rather than every notification
using the wrong address:

- `app/routes.py`: dashboard join requests, the participation form, and reapply
  notifications interpolate `request.host_url` directly.
- `create_test()` supplies a browser-derived URL to the new-test announcement.
- `app/payments.py:review_payment()` builds a rejected-payment resubmission link
  with `url_for(..., _external=True)`, so the request host determines that URL.
- `_resolve_service_base_url()` and `send_group_test_notification()` already
  honor the configured URL in some paths. Other URL construction is scattered
  across Telegram/Public Results, BST, welcome messages, and email branding.
- `app/saas.py:managed_public_url()` establishes the existing managed-deployment
  public URL override. Preserve this precedence rather than breaking the managed
  tenant contract to fix standalone instances.

### Proposed change

Introduce a shared `app/service_urls.py` helper for the public application base
and endpoint URLs. Precedence should be:

1. Managed `GTT_PUBLIC_URL`, when managed mode supplies it.
2. Configured `service_base_url`.
3. An explicitly configured, validated application-host fallback, if supported.

A valid configured public URL must always win over the current request host,
including alternate admin domains and HTTP/HTTPS differences. Normalize trailing
slashes, validate schemes, preserve a configured subpath, and append route paths,
queries, and fragments without duplicating a deployment prefix. Do not rewrite
external laboratory report URLs, payment-provider URLs, or Telegram deep links.

Migrate outbound URL builders to this helper, including join/reapply, new-test
announcements, payment review, ordinary notifications, BST notices, and generated
public-result links. Audit email asset URLs as well: `branding.asset_url()` can
use request-derived external URLs. Keep browser navigation relative.

Missing-base behavior needs an explicit rule: recommendation is to report a
configuration problem and omit a broken outbound action link rather than sending
an arbitrary browser host or `localhost` to members. Keep any request-host
fallback needed during initial webhook setup explicit and separate from the
notification URL helper. This policy is not necessary to delay the immediate
fix when `service_base_url` is already configured.

### Implementation and acceptance

One focused change: introduce the helper, replace callers, and add regression
coverage. No schema migration is expected.

Acceptance cases:

- Admin opens an alternate domain; recipients still receive the configured URL.
- Admin uses HTTP while the configured URL is HTTPS; outgoing links remain HTTPS.
- Managed URL overrides local configuration only in managed deployments.
- Join, reapply, payment rejection, and test announcements all use the same base.
- Worker-triggered messages generate valid URLs without a request context.
- Trailing slashes, configured path prefixes, URL fragments, invalid/missing
  settings, and unrelated external links behave consistently.

Relevant coverage: `tests/test_notifications.py`, `tests/test_security.py`,
`tests/test_control_plane.py`, `tests/test_bst.py`, and focused URL-helper tests.

## Issue #54: multiple certificates per test/result

### Findings from current code

- `GroupTest` and `PublicResult` each have a single `results_image_key` plus one
  `results_link`. Upload/edit operations replace the current file.
- `app/templates/result_detail.html`, My Results, exports, and secure file routes
  are built around that single file.
- `enqueue_analysis()` selects its source from those singular fields. Analysis
  runs already store an immutable `source_reference`, but do not identify a
  result attachment collection.
- Telegram review keeps one `draft_results_image_key`; adding another image/PDF
  replaces it. Albums currently generate separate submissions rather than one
  logical multi-file result.
- The storage validator already accepts supported image/PDF formats. The gap is
  attachment ownership, lifecycle, presentation, and analysis integration.

### Recommended product behavior

Make multiple named attachments the primary solution. Users can retain separate
Mass/Purity/Identity and Endotoxin certificates under one result, view each, and
download each. Default labels can use original filenames; editable labels and
ordering make the collection understandable. Keep an optional primary/cover file
for existing previews. Existing external report links continue to work.

Do not make forced PDF combination the storage model. A combined PDF or ZIP can
be a later convenience download derived from the retained individual reports.
This avoids making document conversion a prerequisite for fixing the issue.

### Data and compatibility

Add a `ResultAttachment` model with exactly one owner: Group Test or Public
Result. Proposed fields: owner IDs, storage key, original filename, display
label, content type, byte size/hash, display order, uploader, creation time, and
active/removed state. An optional association to lab-test rows can be added if
needed; a certificate may cover several analysis types.

Use an additive migration and idempotent backfill for existing single-file
values. Backfill database references without copying stored objects. Introduce
a collection accessor with a legacy fallback before switching readers. Keep the
old primary-file fields compatible until all callers are migrated; avoid an
intermediate release in which old results disappear or replacement deletes an
attachment still referenced elsewhere.

Add `attachment_id` to analysis runs while retaining existing historical
`source_reference` records. Treat each file/version as a stable source. Removing
or replacing a file must not physically delete an object needed by an active
analysis; stale analysis must not apply findings from a removed source.

### Implementation slices

1. **Attachment foundation:** schema, backfill, collection/primary-file accessors,
   file ownership checks, and safe removal/storage lifecycle.
2. **Web workflow:** add several files, label/reorder them, remove one without
   losing the others, and show the collection in test detail, Public Results,
   My Results, and exports. Apply authorization to every attachment ID and every
   preview/download, not only to its parent page. Retain the paid-participant
   gate for private Group Test results and existing Public Result visibility.
3. **Analysis and Telegram:** queue runs for identified attachments, identify the
   file behind each finding, and expose conflicts across certificates rather
   than silently overwriting the same result row. Update Sources to add/remove
   individual files. Group Telegram album fragments into one logical submission,
   and offer an explicit completion action for files sent separately. Keep
   review/cleanup ownership for every contributing message.

Uploads need count, per-file, and total-byte limits, with the existing HTTP upload
limit considered. Validate content using existing storage rules and support
partial-failure recovery without orphaned files or losing successful attachments.
Preserve the existing auto-analysis setting and tenant entitlement checks. Show
how many analyses a batch will request; metadata-only edits and viewing files
must not trigger extra provider calls. Reuse the current analysis process.

### Acceptance and rollout

- Existing single-file and link-only results remain usable after migration.
- At least two PDFs/images can belong to one result, with separate names/previews.
- Removing/replacing one attachment preserves the rest and their ordering.
- Guessing another result's attachment ID cannot bypass access checks.
- Multiple certificates can contribute findings with clear source attribution;
  conflicting values require review, and one failed source does not lose others.
- Telegram batches create one result, and Approve/Reject clean all associated
  prompts/replies using the shared cleanup mechanism.
- Backfill, file-only results, stale/in-flight jobs, duplicate files, upload
  failures, count/byte limits, exports, and phone/tablet layouts are covered.

Relevant code: `app/models.py`, `app/storage.py`, result routes/templates,
`app/export.py`, `app/result_analysis/`, `app/telegram_result_review.py`, and COA
intake. Add migration, attachment-lifecycle, permission, analysis, and browser
tests alongside the existing result-analysis/security/storage coverage.

First-release decisions: multiple files for both Group Tests and Public Results
(recommended), file-count/total-size limits, and whether Telegram batching ships
with the web workflow or as the next increment. Combined downloads can wait.

## Issue #55: assign a manager to an individual test

### Findings from current code

- Management routes mostly use the global `@admin_required` decorator.
- `GroupTest.created_by` records who created the test; it is not a delegated
  manager assignment and should retain its existing meaning.
- `GroupTest.can_user_see()` and the private-result helpers distinguish admins
  from participants. A non-participating manager cannot currently see a test
  after Recruiting or retrieve its protected reports.
- Payment proof/review authorization lives separately in `app/payments.py`.
  Exports, analysis routes, bulk participant actions, templates, and bot test
  listings also contain independent admin/member checks.
- The global action queue now mixes BST and other workloads. Opening it to
  managers would expose unrelated work; use a test-specific management entry.

### Recommended role model

Add an optional `manager_user_id` to `GroupTest`. An administrator creates the
test and assigns an active ordinary user. Support one manager per test initially,
with reassignment/removal controlled by administrators. Do not promote that user
to global admin or overload the creator field. Existing tests start unassigned.

Centralize `can_manage_test(user, test)` and capabilities for participation,
results, payments, and cost administration. Authorization must resolve the
actual owning test for participant, attachment, analysis-run, and proof IDs;
never trust a submitted `test_id` to scope an unrelated object. Keep managed
subscription and analysis-entitlement restrictions in force.

Proposed first-release permission matrix (requires product confirmation):

| Action | Assigned manager | Site admin |
| --- | --- | --- |
| View assigned test and its operational roster | Yes | Yes |
| Edit description, lab details, and normal lifecycle status | Yes; honor frozen-cost rules | Yes |
| Approve/deny/reopen participation for that test | Yes | Yes |
| Upload/manage reports and review that test's analysis | Yes; existing entitlement applies | Yes |
| View that test's reports in a management capacity | Yes, without becoming a paid participant | Yes |
| Send notifications to that test's participants | Yes | Yes |
| View fee amounts/payment status | Yes, scoped to that test | Yes |
| View receipts and confirm/reject payments | Optional explicit permission; default off | Yes |
| Unlock/reprice frozen costs or alter financial history | No by default | Yes |
| Assign managers, create new tests, or delete tests | No in the first release | Yes |
| Manage users, global settings, Public Results, or BST | No additional access | Existing role rules |
| View the global mixed Admin Action Queue | No | Yes |

Managers should enter through **Manage this test** on the test detail page and a
**Managed by me** dashboard filter. Scoped exports must follow the same field
access as the UI; do not grant an admin backup/export as an accidental shortcut.
If payment review is delegated, prohibit self-verification of the manager's own
payment and record who made each decision.

### Implementation slices

1. **Policy and assignment:** settle the permission matrix, add the nullable
   assignment plus an audit trail, implement central policies, and test them.
   Deactivation denies management immediately. Revocation/reassignment takes
   effect on every request. Preserve creator history and handle account merges
   explicitly in the existing merge preview/transfer logic.
2. **Scoped management:** add the assignment control and test-detail toolbar;
   migrate relevant test, participant, result/attachment, analysis, and export
   endpoints to owner-aware policies. Keep global admin-only operations protected.
   Mixed-ID bulk requests must fail safely rather than update other tests.
3. **Workflow integration:** include the assigned manager in appropriate join,
   reapply, and test-specific alerts, deduplicating admin/manager recipients.
   Notify assignment/revocation through the existing preference-based delivery
   path and canonical URLs from #53. Reconcile Telegram/Discord test visibility
   and template context without granting global bot-admin privileges.

### Acceptance and rollout

- A normal assigned user can operate their test through the detail page without
  receiving the global admin menu or access to other tests' data.
- The same user cannot gain management by being a participant or creator alone.
- Direct URLs, forged participant/proof/attachment IDs, bulk actions, bot
  commands, and analysis operations enforce the same test boundary.
- Closed/private test visibility works for the manager, while ordinary unpaid
  members remain subject to the existing result gate.
- Revocation, deactivation, reassignment, account merge, and stale forms cannot
  preserve access. Management actions are attributable in the audit history.
- Cost freezing, payment confirmation, subscription read-only mode, and feature
  entitlements keep their existing protections.

Relevant coverage: new policy tests plus security, participation, payments,
account-merge, costs, analysis, bot visibility, migration, and browser workflows.

The most important decision before implementation is whether managers may review
payments and unlock/reprice costs, and whether those should be separately granted
per-test capabilities. Admin-only assignment/deletion and no global admin access
are recommended regardless.

## Completion and review process

For each issue, implement a focused change against this plan, run the relevant
existing suites plus the new acceptance cases, and perform an isolated browser
workflow where UI changes are involved. For #54/#55, exercise migrations with
existing records and verify recovery behavior before deployment.

The current review is static analysis and planning, not an executed reproduction
of every issue or a fresh regression run. The direct request-host interpolation
for #53 is verified in source; #54/#55 are verified structural capability gaps.
No issue is recommended for closure based solely on this review.
