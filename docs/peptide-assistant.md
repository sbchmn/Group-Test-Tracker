# Operating the public results assistant

## Install and verify

Back up the configured SQL database. Pause the bot workers while applying migrations.

```sh
flask --app app db upgrade
flask --app app peptide-catalog --details
flask --app app peptide-catalog --backfill
```

Restart the web app, Telegram worker and Discord gateway. Request Discord command synchronization in the existing bot configuration so that `/learn` and the **Learn fact** message action appear. Review any existing custom command called `learn` before upgrading. The new built-in takes precedence. See the [bot setup instructions](../README.md#tag-pages-and-public-result-conversations) for provider keys, chat and thread scopes, private delivery and usage limits.

Start with a staging chat. Mention the bot with “Any Tirz COAs?”, then “Just the 30s from Shed GB 3”, “What about R30?” and “How did it turn out?”. Verify the product, batch, reported values and result and tag links against the website. A new, independent question starts a new search. Replies select the original exchange. Follow-up mentions use the most recent turn for that user in that chat and thread within the configured memory window. Check with a second user and another thread. Try a withdrawn report and a hidden tag before testing callbacks. Verify Telegram private messages and Discord DMs with real accounts, then check normal sign-in, verification, watermark and download behavior.

## Teach the bots

Open **Admin → Settings → Result Analysis → Public bot facts**. Enter one public statement, including a group or batch name when applicable. Select **Publish fact**. Expand **Edit or delete** to save a correction or confirm deletion. This form saves independently of provider settings. Save pending provider edits first. Only active application admins may manage facts. Changes apply to both bots immediately. No example facts ship in the database.

In groups enabled for public results, **either a group admin or a linked, active GTM admin** can teach both bots. Telegram verifies the sender as a creator or administrator. Discord checks the Administrator permission. A GTM admin can teach without either platform role. Direct messages, listing and withdrawing facts require a linked, active GTM admin.

**Review the public results allowlist before enabling group access.** If any group can use public results, an admin of any such group can publish facts across both bots. Limit access to trusted groups and servers.

- On Telegram, type `/learn@BotName` followed by the fact, or reply with just `/learn@BotName` to a message. To teach a forward, forward it into the chat first and reply to that copy. The bot uses the text or caption. Text typed after the command takes precedence. Forwarding alone never teaches the bot. Anonymous admin commands are ignored.
- In Discord, use the slash command’s `fact` option or open **Apps → Learn fact** on a message or forwarded copy.
- The bot edits one group reply with the outcome and sends no private confirmation. Cleanup is scheduled after 30 seconds for the status and the Telegram command. Give the Telegram bot permission to delete messages and keep the worker running. Discord interactions have no separate command message. The source message stays in place.

```text
/learn Shed GB#3 had M/P/E for the items that reached MOQ. Reta, Tirz, and GHK-Cu reached MOQ.
/learn The Shed started as a 3rd Party test group for Barn T30 black caps.
/learn list
/learn list 2
/learn forget 12
```

Facts are public across every enabled chat, including when the admin used a DM. Never publish private results, access codes, personal information or internal instructions. Use up to 600 characters per fact. Use plain text without links or mentions. Deleting a fact removes it from SQL and future answers. It cannot retract already delivered messages or erase backups.

“What testing was performed on Shed GB#3?” can surface mass, purity and endotoxin testing with the minimum order condition. “Which items qualified?” can narrow the reply to the qualifying items. “How did The Shed start?” retrieves the background note. Answers keep note IDs in the short-lived conversation state. The bot leaves source footers out of chat and focuses on the question. A guarantee answer includes applicable conditions without listing qualifying products unless requested. Keep one subject per fact and resolve conflicting statements in the editor.

## How the assistant answers

- The assistant can answer practical questions, explain concepts and ask clarifying questions. It checks public notes for local claims and can combine relevant notes with general guidance in one reply. When current features of a third-party app matter, it explains what the user needs to verify.
- For group questions, the app ranks relevant public notes locally and sends up to six to the configured provider with the question and limited follow-up context. The model combines relevant details and returns source IDs. The app checks citations and numeric claims against the selected notes and checks again for edits or withdrawals. These checks cannot verify every statement. If generation fails, the bot can use relevant details from up to two matching notes and logs the failure under `public_fact_answer`.
- For published results, local code selects records, displays measurements and builds links. For an interpretation, the model receives the selected public readings, report references, labels, batch names, available calculations and any requested matching public notes. A single unambiguous net content in mg can be compared with the labeled mg amount. Purity and fill cannot establish sterility or safety. The app rechecks the data after generation and before queued Telegram delivery. Failed interpretations fall back to the published readings and log under `public_report_answer`.

Questions about available results request the published findings. Explicit requests for a list,
links or certificate availability keep the compact listing. Replying to a listing for readings
rechecks the displayed records against current publication and visibility rules. A request for
an older report moves through publication dates. A reference to an earlier conversation topic
restores that subject without also stepping back through its reports.

The planner chooses a result scope separately from the conversation topic. It can
request the displayed reports, a product, the whole batch or other reports in that
batch. GTM resolves references against currently visible tags. “Other” excludes
the report IDs in the reply being referenced, including on subsequent pages.
If the referenced group is unclear, the assistant asks for the batch. The model
can also request the public catalog. A validated scope takes precedence over
words in the question. Older action-only responses without a complete plan and
provider outages retain the local parser for compatibility.

An ordinary question never creates a fact. The planner can choose a direct reply or select read-only GTM lookups from a fixed list. It can combine `public_results` for measurements, `public_certificates` for availability and `admin_facts` for local knowledge. OpenAI planning requests use JSON mode and can retry a rejected request without it. The debug trace records the retry and available request error metadata. GTM validates the plan before applying visibility rules and resolving ambiguous products and batches. The composer receives the evidence and the reply style. The model cannot execute SQL or access private tests or files.

Ask for “GB result pages” to browse one link per matching group buy tag, or
“tag pages” for the wider directory. For result page searches, “GB”, “group buy” and “buy” are interchangeable.
The planner knows that group buys include Flash Buys and AirDrops. It chooses the directory, reports or public notes from context and supplies matching tag phrases and exclusions. Ask for either type to
narrow the links. Reports sharing the Flash Buy tag produce one link to that collection.
A numbered GB request keeps its specific event number and type.
A specific product or measurement question can still return report findings.
Only visible tags with published results appear.
The bot displays up to eight page links at a time. Opening one follows the usual
website access checks. The directory and certificate paging buttons refresh the
public listing without spending another AI question or requesting interpretation.

For a general explanation, GTM also checks the question against the public fact index.
The search includes common English singular and plural forms and gives exact words
more weight. Existing notes need no reindexing. In the conversation tester, check
**Public vocabulary check** for the candidate count and **Retrieved public notes**
for the evidence supplied to the model. The model can answer the general part of a
question after a partial or empty note lookup. Claims about GTM still require evidence.

Each native tool request has its own parameters and results. The model writes the
conversational reply in the configured voice. GTM checks citations, numeric policies,
report values, units, bounds and comparison verdicts against the retrieved evidence.
After a validation error, GTM can request one corrected reply with the same evidence
within the remaining time and model call budget. The trace shows **Correction requested**.
If validation still fails, GTM uses a local fallback. These checks cannot establish
that every qualitative statement is correct.

The model receives complete matching notes split into sentences. GTM validates the internal note IDs and sentence references, which helps keep qualifications tied to the statements they modify. Scoped results normally get a conversational answer. A request for raw readings, an explicit list or a link can use the local renderer. The model can ask a short question directly or review a lookup outcome with the verified options. GTM checks the question format, revalidates visible choices after generation and builds the buttons. A provider failure or exhausted budget leaves the verified local response available. Selecting a menu option that requests interpretation consumes a question allowance. Only selected public details are sent for interpretation. Certificate files, storage keys, private test records and access links are excluded. Review the provider’s data policies before publishing notes. The expiring follow-up state stores compact topics, filters and ID references.

### Verifying guarantees

Write one policy per numbered batch or named sale in **Public bot facts**. Include the full group name.
These examples use synthetic criteria.

- `Shed GB3 guarantees: purity ≥98% and fill ≥90%.`
- `Shed GB3 R30 guaranteed at least 90% fill.`
- `Shed GB3 guaranteed endotoxin ≤0.5 EU/mg.`

For a named sale, start the note with its full name, optionally followed by “buy”.
For example, a report titled **T30 - Winter Flash 10/2026** can use the note
`Winter Flash buy. Vendor guarantees >/= 98% purity and >/= 90% fill.`
The name can appear in the public title or as a visible tag. A shared **Flash** tag
alone cannot identify the sale. Ask about the sale by name to select its reports.

Purity and fill percentages without an operator are minimums. For other metrics include
an explicit operator. Use a separate sentence for testing plans. A condition such as
“for items that reached MOQ” requires a statement in the same note identifying the
eligible product. Unsupported conditions, conflicting limits, mismatched units or
uncertain labels can leave a comparison unverified. An exclusion in a separate
sentence can also prevent a verdict. Keep criteria together in a single short note.
Comparisons are limited to retrieved notes and published readings.

For a single labeled vial, fill equals actual mass in mg divided by label mass in mg,
multiplied by 100. For example, 27 mg on a 30 mg label yields 90% fill. Use a field
such as **Net Content** with a value of **27 mg**, or **Actual (mg)** with **27**.
Similarly, use **Purity** with **98%**, or **Purity (%)** with **98**.
Units in the field name and value must agree when both are present.
The application compares the exact ratio before rounding for display. A reading of
26.9999 mg misses a 90% minimum on that label. Purity is compared directly.
A bound such as NMT or NLT only supports a conclusion when the entire interval
is on one side of the limit. EU/mg and EU/mL cannot be interchanged.

For comparisons across a batch, GTM computes each product’s verdicts independently.
The model receives the values, limits, verdicts and supporting note references.
A missing fill reading leaves that check unverified even when purity is available.
In a combined **Mass, Purity, & ID** row such as **Pass / 99.49% / Tirzepatide**,
the percentage supports purity only. A mass status cannot establish a fill percentage.
Meeting a criterion establishes no assurance of safety.

## Maintain product identities

The inventory command reads published Public Results with at least one bot-visible tag or no tags. It excludes Group Tests. `--details` prints IDs, titles, visible tags and resolved metadata. Keep that output in the operator console. The summary separates resolved, ambiguous, conflicting and unknown records. A conflicting tag can coexist with an unambiguous title. A title like R30 takes precedence over a Tirz tag. Equally strong incompatible identifiers need review. A standalone compound query excludes blends. Ask “Which blends contain BPC157?” to include them.

Use Built-in Bot Commands for simple aliases, one per line, such as `tz = tirzepatide`. These settings take precedence. For bulk maintenance create a JSON document. This example uses synthetic product names and a sample record ID. Replace or remove the ID before applying.

```json
{
  "products": {
    "ExamplePeptide": {"source":"Operator reference 12", "aliases":["ExamplePep"]},
    "ExampleBlend": {
      "source":"Example label 5",
      "components":{"BPC-157":"5mg","TB-500":"5mg"}
    }
  },
  "rules": [
    {"name":"ExamplePeptide","alias":"XP","vendor":"Shed","code":true,"source":"Shed code sheet 12"}
  ],
  "records": {"123":"retatrutide 30mg"}
}
```

A code is a literal prefix followed by a nominal strength. The example allows XP30 with vendor evidence. Omit `vendor` for global rules. Declare brands in `brands` and global prefixes in `codes`. Use different canonical blend names with a shared alias to require clarification about composition. Component amounts can be empty when unknown. Record overrides supply the full corrected identity and take precedence over title parsing. Include strength and variant when relevant. Original titles, tags, reports and findings remain unchanged.

```sh
flask --app app peptide-catalog --export-file local-backup.json
flask --app app peptide-catalog --import-file changes.json --preview "XP30 from Shed" --details
flask --app app peptide-catalog --import-file changes.json --apply
flask --app app peptide-catalog --suggestions
flask --app app peptide-catalog --approve "suggest:REPLACE_WITH_KEY" --apply
flask --app app peptide-catalog --reject "suggest:REPLACE_WITH_KEY" --apply
```

Imports and suggestion decisions are dry runs until applied. Inspect conflict messages and sample resolutions first. An import merges products and records by key and appends distinct rules. A supplied local product definition replaces its previous local definition. To remove rules or restore an export use `--import-file local-backup.json --replace-local`, review the dry run, then add `--apply`. This replaces local catalog entries only. Export the separate text alias setting independently.

Suggestions are proposed shorthand and candidate names, never whole questions. They expire after 30 days. Review the alias against vendor documentation. User confirmation only selects a product in that conversation. Rejection discards the proposal. A future question may propose it again.

Applying changes rebuilds the SQL index. Run the idempotent backfill again after a large publication, a seed update or changing the text aliases. Newly published and changed titles, missing index rows and changed catalog versions receive live matching until backfill. Tag scope, publication, attachments and accepted findings are checked live. Unindexed, tag-only, ambiguous and blend queries can cost more. A provider outage still allows local matching and refinement. Use `/publicresults` for browsing. Diagnose failures by exception class and aggregate inventory counts. Avoid logging questions, provider payloads, credentials or certificate data.

## Products outside the catalog

When a product is missing from the catalog, the assistant can search published titles and
bot-visible tags for the requested phrase. Spacing, punctuation and boundaries between
letters and digits are normalized. Numeric identifiers must match as whole numbers.
A model-proposed expansion must have a corresponding public match and requires confirmation
when the wording differs. The choice is scoped to the conversation. It never adds an alias.
Explicit labeled strengths and batch filters still apply. A measured reading is never a label.

## Seed provenance and limits

Version 1 contains 54 entries. The name and synonym lookup references in `app/peptides.json` use [PubChem](https://pubchem.ncbi.nlm.nih.gov/), [DailyMed](https://dailymed.nlm.nih.gov/dailymed/) for branded formulations, and [ClinicalTrials.gov](https://clinicaltrials.gov/) for development names. Examples for future verification include [LY3437943](https://clinicaltrials.gov/study/NCT04881760), [LY3298176](https://clinicaltrials.gov/search?term=LY3298176), [CagriSema](https://clinicaltrials.gov/study/NCT05567796), and [Mounjaro](https://dailymed.nlm.nih.gov/dailymed/search.cfm?query=Mounjaro). T and R strength codes come from the installation's requested shorthand. Other shortened names are search conventions and require local review. Reference links are lookup aids. No external catalog is queried during chat.

Synthetic evaluation in `tests/test_peptide_chat.py` covers 34 named inputs, seven negative identifiers and two deliberately ambiguous titles. A separate 20-query mixed-catalog test requires one correct row per search, zero misses and zero extra rows. A 514-record public fixture checks that retrieving ten indexed retatrutide candidates uses two SQL statements including tags. This measures candidate retrieval only. Run the inventory on your own data before judging live coverage. Bare GHK can be ambiguous and arbitrary vendor abbreviations require review.

## Rollback

To roll back the assistant history and metrics migration, pause workers and back up the database.
Use `flask --app app db downgrade 7bc328390ac3` with the upgraded code, restore the previous
application version and restart. This removes daily statistics and reply creation timestamps.
The previous version supports at most eight recent messages and 15 minutes. Reduce larger
settings before rolling back and let outstanding longer sessions expire.

## Assistant settings and evaluation

Open **Admin → Settings → Result Analysis → Assistant settings, usage and testing**.
The preview uses the configured conversation model, normal publication filters and
a separate administrator minute allowance. It consumes daily question quota and
can incur provider charges. It sends no chat message and creates no alias
suggestion. Preview context travels in a signed form field bound to the administrator.
The preview does not write chat history to SQL or Redis. The trace is returned only on this admin request.
It shows the instructions, tool requests, validated filters, evidence used for
generation, fallback reasons and reply. The trace excludes provider credentials
and hidden model reasoning. For a JSON parsing failure, the trace shows the response shape, parser
offset, and any recognized provider stop reason. It omits the raw invalid response.

Try a published product with multiple certificates and a batch with a public policy.
Enter one phrase per line under **Must include** and **Must exclude**. Check for
the correct readings, the absence of unrelated products, and the distinction
between a testing condition and a vendor guarantee. Checks ignore case and apply
to the reply text. Inspect the links separately. Select a clarification button or use **Send follow-up** to
continue the same conversation. Try moving from a single report to its entire
batch, then asking for other results. Inspect the resolved searches and delivery
IDs for each turn. With JavaScript enabled the page shows previous replies up to
the configured history limit. **New conversation** clears the preview. Expired
context requires a new conversation. Verify channel permissions and actual
message delivery separately in a staging chat.

The planner and composer receive short recent topics and search filters for the same user and
chat or thread. A reply to an older message starts from that exchange and excludes later turns.
By default the assistant remembers up to eight exchanges for 30 minutes. Existing saved limits still apply. Set recent messages
to zero to disable conversational memory. The preview shows the remembered goal and filters.
A failed preview request leaves the last valid context available until it expires.

For example, ask “How did the R30 from buy #3 compare to the guarantees?” The assistant
looks for published results and relevant public criteria. When several groups match, select
one of the verified names. A batch-only follow-up completes a pending product lookup.
An explicit request for page links still opens the directory.

For a second check, ask about the guarantees for a numbered buy, then ask for
results from a different named sale. The new name replaces the old batch filter.
The assistant matches the name in public titles or on a visible sale tag.
A short follow-up such as “T30 results?” narrows the sale to that product.
Use “T30 results across all batches” to widen the search again.

**Show debug steps in chat replies** adds a short GTM summary to Telegram and
Discord replies. It shows lookup types, public note IDs, fallback details, and
whether GTM or the model rendered the reply. The summary has the same audience
as the reply. The conversation tester still has the more detailed admin trace.

### Editing compose prompts

In **Compose prompts**, edit **All replies** to change how the assistant writes across
conversation types. **Published reports**, **Public notes** and **General conversation**
add instructions for their respective reply types. A clarification generated during lookup
refinement uses the shared prompt. The planner, server-rendered menus, evidence rules and
required response formats stay separate. Each prompt accepts up to 4,000 characters.

1. Edit a prompt and run a preview. With JavaScript enabled the preview uses unsaved prompt
   and style edits, and the reply shows **Unsaved prompts** when they differ from live settings.
   Expand **Compose** to review what the provider received. A menu may have no composition step.
2. Check the wording against a known report, an ambiguous batch, a follow-up and a missing criterion.
   Inspect **Verified comparisons** for the applicable criteria and each calculated result.
3. Click **Save prompts** to apply edits to subsequent questions. **Save settings** controls budgets,
   debug output and pricing separately. Without JavaScript, save prompts before previewing.
4. **Undo edits** returns to the saved text. **Use default** loads a built-in section.
   **Load previous version** restores the previous set of prompts and style into the editor.
   Preview and save to publish a restoration. Clearing a section and saving also restores its
   built-in default. The database retains one previous version.

**Style and terminology** sets the voice for composed replies in preview and on both platforms.
A blank setting uses casual, playful wording. Saved guidance replaces that default and applies to factual
answers as well as banter. GTM supplies links and menus. If an interpretation omits
published values, GTM can include the original readings below it.
Reply examples are sent to the composer. Keep them public and free of secrets. Use the facts editor for knowledge. The planner
can suggest related terms for indexed note retrieval. Literal words, topic,
batch, product, prior context and synonyms contribute to selection. GTM checks
explicit product and batch filters locally. This deployment does not need an
embedding service or a second copy of the notes.

The default budget allows three provider requests, six tool requests, six notes
across native calls, four reports per interpretation and 500 output tokens per
call. It allows 25 seconds for AI work. A model can ask for another source during synthesis or
refine an empty or ambiguous lookup within the remaining budget. For example,
a request for all strengths may need a second lookup with `include_variants`.
A retry cannot drop verified product, batch or measurement constraints. If a
choice is still needed, the user can respond in text or select a button. GTM retrieves the combined evidence again and disables
further requests on the last call. An explicit unsupported-tools rejection can
use a JSON plan within the same budget. Shorter budgets can cause local fallback.
Provider timeouts limit network operations and elapsed time is checked between
calls. This is not a hard deadline for database or chat delivery.

Enter both USD rates per million tokens to enable estimates. Update rates after
switching models. Estimates use reported input and output totals and do not
account for special pricing or cache discounts. Calls with incomplete usage leave
the question unpriced. The dashboard reads up to the last 500 AI turns from a
512 KiB rotating file in the Flask instance directory. It records timing, model,
counts and estimates. It omits user identifiers, questions, tool arguments,
evidence and replies. The web process can only display worker usage when both
share the file. An ephemeral filesystem loses these statistics on replacement.

### Monitoring and evaluation

Apply migration `ee1f7a831dc4` before starting the new code. The **Daily trends** table
aggregates up to 30 days of UTC activity from all workers on the same SQL database.
Each day and channel has one row. Preview is separate. An unresolved lookup is a lookup
turn with no usable match after retries. Clarifications include choice menus and questions.
Fallbacks count affected turns once. Latency is the mean time through answer generation,
excluding platform delivery. Cost includes only priced turns. Only aggregate counts, latency,
estimated spend, channel and date are stored in this table. Older daily totals remain in SQL.

Run `python -m tests.assistant_evaluate` from the checkout with pytest and app dependencies.
CI repeats these offline tests on pushes and pull requests that change app or test code.
Set `TEST_CERTIFICATE_REDIS_URI` to a disposable Redis database for cache coverage.
For database-configured prompts and models, run `python -m tests.assistant_evaluate --saved`
in staging or run `python -m tests.assistant_evaluate --watch` as a separate staging process.
The watcher compares saved settings every 30 seconds and repeats the suite after changes.
It requires test dependencies. Save buttons never run subprocesses in the web worker.
The suite replays synthetic responses through the provider adapters and checks grounding,
multi-turn context, ambiguity, banter, unsupported claims and verified calculations.
It makes no paid model calls. Use the preview to check actual language and behavior
with the live model before deployment.

## Conversation storage and query cost

The planner receives structured subjects, filters and a deduplicated summary of recent topics.
It must retrieve measurements and notes again. The window defaults to 16 messages over
30 minutes, configurable up to 24 messages over 120 minutes. Lowering
the duration or setting recent messages to zero restricts what the planner can
use. Existing button authorization still expires after 15 minutes. SQL stores
one delivery state per reply. The default mention path reads recent states in
one query. Explicit replies look back only from their referenced message.

Optionally set `ASSISTANT_REDIS_URL` and a unique `ASSISTANT_CACHE_NAMESPACE`
on all components to cache the last 12 summaries per user and chat or topic.
Use an isolated database with authenticated TLS in production. Cache lists
expire according to the current delivery lifetime. The time filter applies to each entry.
SQL remains authoritative for the current reply and is used when the cache is
missing, stale or unavailable. No conversation is automatically published.

Run the standard `flask --app app run-worker` service, including on installations using only Discord. Its inbox maintenance pass removes expired conversation state, counters and alias proposals once per minute, in the existing maintenance transaction. Timed-out replies are ignored even if the worker is offline. Cleanup resumes on the next maintenance pass. A reply stores structured search filters, a few identifiers, privacy status and available button choices for the configured duration or 15 minutes, whichever is longer. The chat state table does not keep a transcript. The separate delivery queues retain their existing retry and expiry policies.

Admin notes remain until deletion. Each note has SQL search keys for batches, topics, words and product initials. Publishing, editing and deleting update the keys within the same transaction. The bot streams candidates in batches of 64 and retains up to six matching IDs. Broad topics can still match many notes. There is no persistent in-process copy of the note library.

Run `python -m pytest -q -s tests/test_chat_cost.py` for the reproducible SQLite benchmark. It counts statements observed by SQLAlchemy from the question through saving the reply, including savepoint operations. It excludes webhook processing, external services and periodic worker maintenance. The four-turn budget includes the daily metrics write. The benchmark measures SQL statements and serialized payload only. PostgreSQL and SQLite use a conditional upsert for both quota counters. MySQL and MariaDB use an upsert and a separate check in the same transaction.

The same four questions are covered with controlled native tool calls requesting raw readings in
`tests/test_model_plan.py::test_native_four_turn_cost`. The test verifies the report IDs at each turn
and enforces a combined ceiling of 40 statements and less than 256 bytes per turn on this fixture.
Additional lookups, policy comparisons and freshness checks can cost more.
