# Benchmark Authoring Guide

This guide defines the maintained DOCX-to-Benchmark workflow. The Platform
owns source identity, Canonical coordinates, questions, answers, Gold evidence
and the immutable Benchmark Release. It does not author a corpus tailored to a
particular RAG.

## 1. Admit a source

Every source record binds:

- a stable document and source-family identity;
- Original DOCX bytes and SHA-256;
- parser, canonicalizer and configuration identities;
- Canonical document digest;
- parsing, structural and locator completeness; and
- source-family isolation and review decisions where the source is held out.

A source can support formal Gold only when parsing, structure and evidence
locators are complete. Partial, unsupported, missing or ambiguous source
representation fails closed. Held-out sources must additionally be distinct
from all registered development families; an undetermined similarity requires
human review.

## 2. Author from evidence

Create questions from verified Canonical evidence backwards. A case must not
depend on filenames, internal IDs, author hints or answer leakage. Its answer
must be fully supported by one or more minimal sufficient evidence paths.

The leakage gate checks both the proposed answer and every registered
`accepted_values` alias at creation, after edits, before approval, at
admission and at freeze.
For example, a hint of `0.017 billion USD` discloses a registered equivalent
of `17 million USD`. The gate identifies the matching value so the author
can revise the question. A short number in a date or a page reference is
allowed. An explicit answer hint or the complete amount with its unit
still triggers the gate.

On upgrade, reopen pending proposals and refresh their structural assessments.
If the current rule finds a disclosed answer, the earlier passing assessment
is stale. Edit the question or the registered answer set and submit the
revised candidate for a fresh review. The platform retains the previous
assessment for audit. It blocks semantic review and human approval while
the leak persists. A pending proposal must agree with the current Case
and Gold before the platform can assess or approve it.

After approval, a formal revision requires its own human assessment. Review
the actual revised question, answer, aliases and evidence together. The
revised Gold must be approved and refer to the exact current approved or
frozen Case revision. The original proposal stays immutable. Its earlier
assessment cannot authorize a changed payload. A leaked alias still blocks
publication. Earlier frozen Releases remain independently verifiable.

For each case record:

- natural question wording and requested answer form;
- accepted answer, approved alternatives and normalization rule;
- answerability classification;
- typed task, modality, retrieval and reasoning labels;
- Canonical evidence alternatives and MSES clauses/paths;
- dependency graph when ordered multi-hop reasoning is claimed;
- negative-scope rationale for abstention; and
- source, model-assistance, review and adjudication identities.

Retrieval difficulty describes source-side location and competition. Reasoning
difficulty describes the operation after evidence is available. A failure by
one reference RAG does not define either label.

### Target admission precedes generation

Discovery persists every structurally formed proposal, including proposals
with invalid Canonical citations, as a rejected target with diagnostic
provenance. A target revision separates the fact-bearing
`primary_object_ids` from disambiguating `context_object_ids`; the compatibility
`source_object_ids` is their union. Its revision digest binds those roles,
capability, route, source/Canonical identity and admission-policy version.

Assessment and workflow state are separate contracts:

```text
assessment_result: null | PASS | WARN | FAIL | REVIEW
admission_state:   PENDING | ADMITTED | REJECTED   (policy-derived)
```

Only a low-risk `AUTOMATED_STRUCTURAL PASS` or an exact-revision
`HUMAN_VERIFIED PASS` is generation-eligible. LLM-assisted PASS remains
pending. A terminal admitted or rejected revision is never edited in place. A
correction creates a pending successor revision, links the old revision through
`superseded_by_target_id`, permanently retains all old admission assessments,
and removes the superseded revision from the generation pool.

Strict admission is the default product mode: pending targets can be reviewed
one at a time but never enter generation. Advanced coverage may atomically
append explicit `HUMAN_VERIFIED PASS` assessments to a reviewer-selected batch
of pending current revisions (maximum 50). It does not admit targets merely by
changing modes, and it cannot override rejected or superseded revisions.

`GET .../targets` retains the complete census. Generation clients may request
`?generation_eligible=true`, but every synchronous, batch, retry and worker
entry point independently enforces admission before any model call.

### Candidate semantic admission and Gold completeness

Structural checks create an append-only assessment, then Review Assist may
create an `LLM_ASSISTED_SEMANTIC` proposal. Neither can approve a Case. The
human decision must cover every quality dimension and every discovered
alternative-evidence candidate. `NO_ALTERNATIVE_FOUND` means only that search
found no candidate; it is never proof that Gold is complete.

Alternative discovery combines normalized witness/answer matching, stable
BM25 ordering, adjacent prose, same-row/same-column/effective-header table
structure, and Canonical relations. These are recall-oriented nominations,
not completeness proof. Review Assist records `POSSIBLY_SUPPORTS` or
`UNCERTAIN` for every candidate and may report only `LIKELY_INCOMPLETE` or
`HUMAN_REVIEW_REQUIRED`; only deterministic exact-witness proof can emit
`CONFIRMED_INCOMPLETE`, and only a human can confirm completeness.

Each human decision binds the exact question, answer, Gold/MSES/dependency
semantics, target revision, Canonical document and policy version through a
canonical-JSON SHA-256 digest. Any edit makes the previous assessment stale.
Formal Freeze recomputes the binding and requires an independent
`HUMAN_VERIFIED PASS` with `evidence_complete=true`; WARN/REVIEW waivers are not
accepted. Difficulty is recorded as `NOT_APPLICABLE_NO_LABEL` until a formal
difficulty field exists, while question type is the reviewed target capability.

For the successor pilot, use the explicit `successor_pilot` release quality
profile. It additionally requires at least eight Human PASS Cases, with at
least four prose and four table Cases, and no known P0 regression. Stable pilot
selection uses `target_id + policy_version`, requests 12 prose and 12 table
targets, and reports a shortfall rather than manufacturing quota fill.
The answer-correctness Judge change is deliberately deferred until such a
successor passes these gates, so first-phase quality changes remain attributable
to Target Admission and Candidate/Gold admission rather than scorer changes.

### Edit and review a candidate

These routes are relative to `/api/v1/authoring/datasets/{dataset_id}`.

1. Supply a nonblank `editor` on `POST /candidates` and on `POST /candidates/{candidate_id}/resolve`. The second request also needs the saved `expected_candidate_version`. If only the second step fails, retry that step against the saved question. Manual answers cannot claim a model origin.
2. An edit through `/candidates/{candidate_id}/review` records the reviewer as the editor of the changed revision. The current Case and Gold retain separate authors. Repeating the same payload does not transfer authorship. A new model answer records its own provider and configuration. The reviewer who approves must be independent of both current authors. A local identity is an audit label supplied by the operator. Use a trusted identity boundary when separate people must be authenticated.
3. Read `/candidates/{candidate_id}/quality-assessments` for history. The batch route `/quality-jobs/{job_id}/assessments` returns the successful receipts from that terminal job in item order. Check job status for individual failures. Both routes mark an assessment stale when its target is superseded. Refresh the current revision before making a new decision. Changing the editor's inputs, assessment binding or reviewer clears pending human checks, alternative decisions and reasons.
4. A semantic batch reads current revisions, targets and peers from a common snapshot. The platform checks the cohort again before saving. A newer edit, even to a peer used for duplicate detection, can invalidate the result. Review the affected item and explicitly request a new assessment.

For a remote proposal, confirm `remote_consent=true` for that action. The configured chat provider uses its own tested endpoint and credentials. A dedicated `RAG_EVAL_AUTHORING_REMOTE_URL` accepts a separate task envelope. A missing credential does not switch routes. A remote 401 is reported as a 502 with `provider_authentication` and creates no proposal. If local generation uses the allowed rule fallback, check for `generation_method=rule`, `canonical-rule-fallback` and the original failure in `provider_metadata`. See [transport and revision tests](../tests/rag_eval_platform/test_authoring_transport.py).

## 3. Separate responsibilities

- Models may propose candidate questions, rewrites, answers, evidence and
  distractors. Proposal output is never approved Gold.
- Programs check hashes, locators, source isolation, duplicate/leakage signals,
  MSES shape, dependency closure and required records.
- Independent reviewers decide naturalness, ambiguity, answer correctness,
  evidence sufficiency/minimality and plausible alternatives.

Cases involving multi-hop, negative scope, conflicts, alternative MSES,
tables or rich structure require the configured additional review. Unresolved
disagreement blocks Release publication.

## 4. Isolate evaluation data

Development and held-out Portfolios use different source families. A held-out
case requires a passed source-admission report before it can be actualized.
Gold remains sealed until code, model identities, query configuration,
ComparisonSpec and AnalysisContract are frozen.

Calibration may use locked BM25, dense, no-retrieval and oracle-evidence
roles to find shortcuts or annotation defects. Calibration outputs cannot edit
Gold, choose Gold evidence or redefine difficulty. Every executable reference
requires a versioned harness, configuration, prompt/model and seed digest.

## 5. Blind operation

The public package contains source and questions; the sealed package contains
Gold and Canonical proof material:

```text
blind/
  source_public/
  questions_public/
  public_manifest.json

sealed/
  gold_answers.jsonl
  gold_evidence.jsonl
  canonical/
  checksums.json
  blind_protocol.json
```

Validate the split before a formal run:

```bash
rag-eval validate-blind-layout blind sealed
```

The protocol enforces:

```text
sealed_at < config_frozen_at < formal_runs_started_at
          <= formal_runs_completed_at < gold_revealed_at
```

Any headline configuration change after Gold reveal is a new, explicitly
post-hoc experiment.

## 6. Publish and use a Release

The Authoring workflow must finish source, case and Gold validation before it
seals an immutable Benchmark Release. The Release pins one Original DOCX,
Canonical identities, reviewed cases, Gold and validation reports.

### Confirm the selected questions

Read `GET /api/v1/authoring/datasets/{dataset_id}/publication-plan`. The response lists approved members, eligibility, exclusion reasons, successor targets, replacement Case IDs and a `selection_digest`. The history can contain an approved question whose target has since been revised. Inspect its successor or explicitly exclude it in the workbench. A replacement needs its own approval.

Send `POST /api/v1/authoring/datasets/{dataset_id}/formal-releases` with `release_version`, `actor`, the exact `selection_digest` from that plan and a nonempty `case_ids` list. Each ID must be unique, approved and eligible. Check the receipt's `case_ids`, `case_count` and `gold_count` against the confirmed selection. The API rejects stale selections, ineligible members and a changed input for an already reserved version with HTTP 409. It never adds a replacement on its own.

If the client lost the response, repeat the same request. The stored publication intent pins the parent, including an absent first parent. An intervening version does not change that choice. A matching replay verifies or resumes that publication. If the selection changed, inspect the plan and choose a new version. Keep the workspace and its review ledger for rebuild verification. Listing an archive preserves it. Deleting an archived workspace leaves the immutable Release available for evaluation, but rebuilding its review history requires the retained workspace. See [recovery tests](../tests/rag_eval_platform/test_publication_recovery.py).

Run admission consumes that Release without regenerating or filtering Gold.
Each RAG receives the same Original DOCX and decides its own parse, chunk and
index behavior. See [Canonical Conformance](../../docs/architecture/CANONICAL_CONFORMANCE.md)
and the [Current Architecture](../../docs/architecture/CURRENT_ARCHITECTURE.md).

## 7. Import public annotations and freeze suites

Use the same custodian-controlled `--home` for every revision, source split
and alias of a study. The local implementation supports development and
simulated sealing. Keep real held-out material in managed storage with
independent access controls. The local reviewer field records an attestation,
with no authentication or access grants. A second home has no knowledge of
the first home's exposure history.

### Review and pin the source

Use JSON files you are permitted to process. The following reference checksums
cover the original development JSON bytes. Neither corpus is bundled.

| Dataset and upstream revision | File and SHA-256 | Review boundary |
| --- | --- | --- |
| [QASPER v0.3](https://huggingface.co/datasets/allenai/qasper/raw/main/qasper.py) | `qasper-dev-v0.3.json` from the [train/dev archive](https://qasper-dataset.s3.us-west-2.amazonaws.com/qasper-train-dev-v0.3.tgz) · `2ae7ee62a65b1c4225791c70de80c2aad4e8998cf1fd4f09a53103db4f21af93` | The [dataset card](https://huggingface.co/datasets/allenai/qasper) lists CC BY 4.0. Review attribution, article rights and annotation disagreements. |
| [TAT-QA](https://nextplusplus.github.io/TAT-QA/) · [870accc4](https://github.com/NExTplusplus/TAT-QA/tree/870accc41953dcde885aabeb963d94aabdc0fbc3) | [tatqa_dataset_dev.json](https://raw.githubusercontent.com/NExTplusplus/TAT-QA/870accc41953dcde885aabeb963d94aabdc0fbc3/dataset_raw/tatqa_dataset_dev.json) · `8da095a819af6db3c14877c6df2d4d29960e41d1a63dd1fa853507bd2a616af5` | The [project](https://github.com/NExTplusplus/TAT-QA/blob/870accc41953dcde885aabeb963d94aabdc0fbc3/README.md#license) lists CC BY 4.0. Verify rights for the underlying reports separately. Context identifiers alone do not establish report independence. |

The [development import audit](../../docs/research/PUBLIC_DEV.md) reproduces
the pinned projections, exclusions, coverage and candidate report links in
a temporary catalog. Candidate file names require independent review before
they can identify a financial report.

Both development sources contain annotations. Treat any development material
already seen as exposed. Record the license and distribution decision for the
specific input. When adding reviewed coordinates, aliases or report IDs, keep
the upstream pin, identify the edited revision and checksum its exact bytes.
Do not use an unlabeled official test split for scoring.

Declare `synthetic` as a JSON boolean on every import, including previews
and prior development contacts. Set it to `true` for constructed examples
and `false` for reviewed public sources. This records the origin of the
material independently of the Worker or model used later.

For an offline example, create a temporary review directory for the bundled
synthetic paper. Use the same shell for the following commands.

```bash
REVIEW_DIR=$(mktemp -d)
cat > "$REVIEW_DIR/metadata.json" <<'JSON'
{
  "dataset": "qasper",
  "revision": "synthetic-1",
  "source_sha256": "4c8dd276a9cab8d92829fbd662152b8efa1c37ec1f69a1fe85779418e466f118",
  "license": "Original synthetic example",
  "distribution_terms": "May be redistributed with this development demo.",
  "source_split": "dev",
  "annotations_available": true,
  "synthetic": true,
  "reviewer": "quick-demo-fixture"
}
JSON
```

From the repository root, preview the proposed cases, answers, evidence
paths, source mapping and losses. Supply a new output path for each preview.
The preview file contains Gold and must stay with the custodian.

```bash
SOURCE=platform/src/rag_eval/resources/quick-demo/qasper.json
.venv/bin/rag-eval --home "$REVIEW_DIR/demo" import-public "$SOURCE" \
  --metadata "$REVIEW_DIR/metadata.json" --review-output "$REVIEW_DIR/review.json"
```

Check every admitted case and exclusion before running a system. For your
own sources, supply the reviewing custodian's identity and actual terms. The
`public_projection` profile binds that attestation to the exact Case and Gold,
including source, conversion and Canonical identities. It keeps the existing
generated-candidate quality gate separate. Imported ledger actions use a
fixed replay epoch. The release and suite record their real publication
times outside the reproducible digest.

```bash
REVIEW=$(.venv/bin/python -c 'import json,sys; print(json.load(sys.stdin)["import"]["digest"])' \
  < "$REVIEW_DIR/review.json")
.venv/bin/rag-eval --home "$REVIEW_DIR/demo" import-public "$SOURCE" \
  --metadata "$REVIEW_DIR/metadata.json" --review-digest "$REVIEW" \
  --suite-key papers --revision 1 --split dev
.venv/bin/rag-eval --home "$REVIEW_DIR/demo" verify-suite papers 1
```

Pass `--digest SHA256` to verify a suite against a previously recorded
`manifest_digest`. A conflicting publication under the same key and revision
fails. Use a new revision for changes. Repeating an identical import is safe.

### Supported projections

The current importer accepts `public-docx-projection/6`. Each dataset ID
binds the conversion digest and every complete case, including the question,
answer, aliases, evidence paths and dependencies. Verification reconstructs
these from the pinned source. A correction requires a fresh review and suite
revision even when the DOCX bytes stay the same. Earlier import ledgers and
public Releases cannot enter new evaluations, including Releases already
copied to a standalone development catalog. The bundled `quick-demo` freezes
suite revision 6 for both datasets.

- **QASPER** accepts a paper-ID map, individual record or list with `id`,
  including columnar sections and questions. Supply `question_id`, `question`
  and `answers[].answer`. Each annotation has one of `extractive_spans`,
  `free_form_answer`, `yes_no` or `unanswerable`. For distinct synonymous texts,
  record the complete reviewed equivalence class in the question's
  `accepted_answers`. Alternatives are scored separately. An answerable
  annotation needs exact, unique paragraph text in `evidence` or a zero-based
  pointer such as `{"section":0,"paragraph":1}`. An optional `text` must match.
  Unanswerable cases use the projected paper as their negative scope. Numeric
  spans must match complete numbers. Questions that reveal the canonical
  answer or a reviewed alias are excluded.
- **TAT-QA** accepts a list of contexts with `table.uid`, rectangular
  `table.table`, `paragraphs` and `questions`. Supply a verified `report_id`
  for document-level suites. Without one, restrict the material to context
  exploration through the private preview. The first table row is a header
  unless `table.header_rows` specifies more. Use paragraph `order` in
  `rel_paragraphs` and zero-based `table_cells` such as `[[1,1],[1,2]]`.
  A declared table reference without cell coordinates retains table-level
  evidence. Blank cells remain mapped and cannot serve as evidence.
  Amounts need a unit or currency and scale (`ones`, `thousand`, `million`,
  `billion`, `trillion` or `percent`). Numeric multi-span sets require review.
  The importer checks the question, annotation and signed operands. For each
  cited cell, it uses the applicable column headers, row label, shared heading
  and units in the cell. For example, a bare 97 in a column headed
  `FY2024 (%)` cannot support a dollar total. A currency label on an unrelated
  column does not change the unit of the cited amount.
  A named exception applies to the matching row or column. Under
  `USD millions except operating expenses in USD thousands`, an increase
  from 80 to 97 in that row means 17 thousand USD. A conflicting
  million-dollar annotation is excluded. Check the cited coordinates and
  declaration in `evidence_paths`. An unresolved exception is sent for
  review. An exception for per-share data does not affect regular totals.
  Check document and table declarations, headings, the question, the answer
  and each cited quantity together. Keep a compound unit such as `万元` with
  scale `ones`. Use an explicit currency code to disambiguate `¥`. A numeric
  span cannot silently become text. Mark per-share derivations for review
  when the source cannot establish the denominator.
  Accounting parentheses and a trailing minus
  indicate a negative value, so `(97)`, `97-` and `97−` cannot witness `+97`.
  Dollar amounts can support a growth percentage through division of like
  units and conversion to percent. Directly quoting a dollar amount as a
  percentage fails. If an exclusion has a `dimension_conflict_` reason, check
  its `question_id` and `evidence_paths` in the private ledger. Derivations support
  exact decimal literals, parentheses and the four basic operations. Division
  by zero and unsupported formulas require review. The importer never executes
  source code.
- **TAT-QA counts** must be nonnegative integers. Omit the scale or use `ones`.
  A monetary unit, percent sign or conflicting noun excludes the question.
  Gold uses `count` and stores accepted noun phrases from the question. For
  “How many years?” a Gold value of `2` accepts `2` and `2 years`. Neither
  `2 months` nor `2 USD` matches. Counts require exact agreement.
  A value of 2 under `Customer count (millions)` cannot establish a count
  of two customers. Verify the multiplier in the original table and check
  the `dimension_conflict_count_scale` or `invalid_count_scale` exclusion
  before correcting the annotation. Counting the rows or reporting periods
  shown in the table is independent of the magnitude of their values.
  The [source unit tests](../tests/rag_eval_platform/test_source_dimensions.py)
  cover these distinctions across cells, headings and whole tables.
- See the synthetic [paper](../src/rag_eval/resources/quick-demo/qasper.json)
  and [financial report](../src/rag_eval/resources/quick-demo/tatqa.json).
  Both formats support document-level `family_aliases`. These are platform
  projections. They measure one DOCX per run and have no official leaderboard
  interpretation.

### Score numeric answers

`typed-answer` 1.9 uses the frozen question to check the metric, direction,
sign, currency and denominator. Before registration, freeze the canonical
value, unit, accepted alternatives, and any nonzero absolute tolerance.
For the same currency and denominator the scorer converts supported
magnitudes to the Gold unit before applying the inclusive absolute tolerance
(default zero). Equivalent scales need no aliases. For a Gold value of
`17 million USD` and tolerance `0.1`, `17100000 USD` is on the boundary
and `17100001 USD` is outside it.

Keep the currency name intact. For example, `17 million Canadian dollars`
matches `17 million CAD` and fails against `17 million USD`. During import,
a table that declares `USD K` or a scale of `1,000` conflicts with a
millions heading. A bare `1,000` in a data cell remains a value.

From the repository root, the following check prints four passes followed
by two failures, with no aliases or tolerance.

```bash
PYTHONPATH=platform:platform/src .venv/bin/python -B - <<'PY'
from rag_eval.contracts.benchmark import BenchmarkAnswerV2
from rag_eval.evaluation.answers import score_answer

gold = BenchmarkAnswerV2(kind="numeric", canonical="17", unit="million USD")
for text in ("17 million USD", "17000000 USD", "17000 thousand USD",
             "0.017 billion USD", "17 billion USD", "17 million EUR"):
    print(text, score_answer(text, gold).verdict.value)
PY
```

There is no foreign exchange conversion. A per-share value cannot match a
total. One percentage point equals 100 basis points. Neither is a percentage.
For example, a change from 80% to 97% is 17 percentage points or 1700 basis
points. The relative increase is 21.25%. Counts always require an exact match.
Bounds, negations, conditional claims and competing values cannot pass as an
exact amount. Failed or truncated executions cannot be repaired by changing
a verdict. Interpret historical Artifacts using their recorded version and
source digest. Their original verdicts remain unchanged.

Use the full metric or count noun in the question. “Non-operating expenses”
and “operating expenses” are distinct even if the values match. For one
employee benefit plan, “1 employee” names the wrong object. Check the
[financial cases](../tests/rag_eval_platform/test_financial_release_claims.py)
when selecting the source table and units. RMB and CNY both denote yuan.
A heading in thousands of yuan conflicts with a Gold in millions of USD.
The importer records an exclusion when it cannot establish a consistent
amount, including for spans. Ordinary text spans remain available.

An alternative such as `17000000 USD` for `17 million USD` denotes that
same amount. The scorer compares each quantity in the canonical unit. An
alias cannot turn `17 USD` into another valid amount. Put a tolerance in
the canonical unit only when rounding is intended.

### Check the claim in context

The scorer uses the frozen question to identify the missing fact in a
refusal. An explicit refusal on an answerable question is incorrect. A
citation alone, a rejected option, or a conflicting assertion cannot establish
the answer. A clear answer can still include a source. An identifier such
as `[7]` or a class label such as `Unanswerable` can itself be the complete
Gold answer. Preserve these tokens in the answer key. A trailing source
cannot supply a missing assertion. For a financial claim, keep the metric
and business unit together, even when the unit follows the amount or the
question names the unit after a dash. An ambiguous scope goes to review.

For formula questions, write out vector or scalar intent. Dot and cross
products stay distinct.
Only established scalar multiplication admits equivalent multiplication
signs. Inspect uncertain claims in the review queue. See the
[answer examples](../tests/rag_eval_platform/test_answer_claims.py).

In TeX, group every multi-token subscript and exponent. For instance,
`x_{12}` puts both digits in the subscript. In `x_12` only the first digit
is attached to the base. Single-token braces are optional. Preserve
parentheses around a compound denominator when transcribing a fraction.
Ambiguous grouping goes to review in either direction.

### Resolve late family conflicts

A custodian may discover a common source after two families have already
been frozen. The registry rejects the entire attempted publication and
records the specific evidence in a separate transaction scope. Neither
the original memberships nor any access pool changes. Verified inputs
without usable questions, including damaged records with recoverable
identifiers, can also supply a link. For a failed projection the importer
retains intact source fields such as abstracts, sections, table rows and
paragraph UIDs for conflict detection only. It never scans questions or
Gold for these links. The source still requires repair and reimport before
admission. Each verified observation retains a
reference to its import ledger. Titles, matching content, paragraph IDs and
aliases can connect later revisions even if an unrelated record caused the
batch to fail. Evidence alone never records a development contact or grants
access to a suite.

The importer freezes each document in a private staging area. It checks
the supplied review digest against the completed batch there. A failed
validation or a digest mismatch leaves the public catalog and the private
Release store unchanged. Concurrent imports serialize the final comparison
and installation. The raw source, snapshots and workspaces precede the
import ledger, which precedes each catalog entry. An installation error reverses
only the current writer's additions. Correct the input and preview it again
before retrying. A removed version cannot be restored by reimporting it.
Do not delete the shared `.public-import.lock` while an importer is running.
After an abrupt process exit, already visible entries can remain. Rerun the
same reviewed batch to finish publication, then verify the suite. Each visible
entry has its ledger, but the catalog has no multi-file commit on power loss.
The [batch tests](../tests/rag_eval_platform/test_public_batch.py) exercise
both validation failures and a failed second catalog write.

The importer validates all question containers before the first Release.
A malformed list, misaligned columns or invalid Unicode rejects the entire
batch. The ledger counts questions only in readable containers and records
the rest as source-level exclusions. Source digests and unique document
IDs must verify before any link can enter the review queue.

Reopen the same home to inspect and adjudicate a link. Use `--managed`
on each command for a controlled home. Keep the optional audit export
private. It includes the witness references, reviewer and rationale and
must point to a new file.

```bash
.venv/bin/rag-eval suite-conflicts --managed
.venv/bin/rag-eval suite-conflicts --managed --audit-output "$NEW_PRIVATE_FILE"
.venv/bin/rag-eval verify-suite "$KEY" "$REVISION" --managed --history-only
.venv/bin/rag-eval review-conflict "$CONFLICT_DIGEST" --managed \
  --decision "$DECISION" --reviewer "$REVIEWER" --reason "$REASON"
```

`pending` and `confirmed` both block new use, including renamed aliases,
new plans and reusing a queued or saved plan. An archival receipt confirms
only the historical digest and review status. It carries no executable
member references. The `kind` field distinguishes
a `family_link` from a `development_contact`. Review each path and each
affected sealed family separately. A `false_link` decision dismisses only
the named incident. A confirmed contact permanently blocks use of the
affected holdout. Replaying the same decision is safe. Changing it in
place is forbidden. Correct the source before resubmitting a dismissed
link. Never recreate a pool to work around a restriction.

Suppose a curator reports development contact with C. A previous sealed
document B names C as an alias, while C names sealed document A and an
unregistered D. The registry isolates the link between A and B and
records contact with each affected family. Dismissing the link alone
leaves both contact reviews open. Even if both reviews later clear A
and B, C, a renamed copy of C and its independent alias D remain exposed.
If an already registered document supplies two aliases, the uncontested
one continues to follow its original family and pool. The registry checks
that branch against its pinned import on subsequent use. See the
[cross-family cases](../tests/rag_eval_platform/test_exposure_paths.py).

A shared passage may be a quotation. The complete source remains pinned
for review. The registry records the independent identity of the document
that quoted it, including uncontested identifiers, title, prose and aliases.
For example, a paper quoting a financial report can still be recognized
after its appendix is removed. The comparison includes near matches across
paragraph breaks and small wording changes. Independent evidence and new
aliases from later contacts remain in scope after a mistaken link is cleared.
Section headings remain in the DOCX and
source map. They do not affect the remaining prose fingerprint. Revisions
previously observed with that same quote cannot silently reattach it.
Review a possible match with the remaining body separately. Clearing a
mistaken attribution can restore the cited family's eligibility while the
reported source remains restricted to development. See the
[contact and retry cases](../tests/rag_eval_platform/test_contact_identity.py).

Explicit reports cover independent sources even alongside damaged or
disputed records. Reporting the same pending contact again is idempotent.
A fresh report of the same underlying contact after dismissal opens a
new incident linked to that decision. A separate link observed while a
decision is pending can require further review.

Use `--record-development-contact` for an actual exposure. A report that
touches an already sealed family returns a nonzero status and creates a
pending incident even if the source was seen before or has no usable
questions. Check `suite-conflicts` before taking any further action. The
original split, pool and receipt stay intact. Independently identifiable
development families in the same report also retain their exposure.
An ordinary failed cross-split import does not declare such a contact.

### Reserve families before development

The `benchmark-suite/2` manifest pins `source_dataset` and `synthetic_source`
from the reviewed imports. The CLI uses the source dataset as the domain.
A suite key such as `papers` only names the suite. For programmatic requests,
`papers` and `science` map to `qasper`, and `finance` maps to `tatqa`.
The registry rejects unmapped domains, mixed sources and attempts to change
a family's material type by repackaging the input.

Before grouping, the registry verifies previously frozen manifests, their
membership records and all pinned import ledgers. Excluded and unselected
sources can connect families across batches. A new link between two
previously separate registered families blocks admission and verification
until reviewed. Missing ledgers or incomplete source evidence also block
grouping. Repair damaged records and review their identifiers before
partitioning, freezing or recording development contact.

Register previously exposed sources even if their questions lack Gold. Use
`import-public FILE --metadata META --record-development-contact`. For a new
labeled fixture with enough independent families, the following local
rehearsal reserves two untouched families before development. Use the same
study home for all commands and subsequent checks.

```bash
.venv/bin/rag-eval import-public labeled.json --metadata labeled-metadata.json \
  --suite-key study --revision 1 --holdout-families 2
.venv/bin/rag-eval verify-suite study-dev 1
.venv/bin/rag-eval verify-suite study-internal-holdout 1
```

The registry groups normalized source IDs, revisions, aliases, paper titles,
content, shared financial paragraph UIDs and shared prose excerpts of at least
ten words. With at least six distinct word trigrams, 75% overlap of the larger
set also joins sources. Review uncertain matches and supply known aliases.
The registry preserves previous assignments and reserves unseen families in
stable family-key order. Each suite takes the release with the most admitted
cases per family, breaking ties by release ID. Other releases are counted as
`duplicate_family`. Pre-partition counts and import exclusions cover the
whole input. Post-partition counts and evidence coverage describe the selected
members. Coverage categories can overlap.

Use `--split sealed_test` for an entire reviewed, untouched labeled set. The
manifest distinguishes `official_test` from `internal_holdout`. Never carve a
demo or a load test from a holdout. If either domain lacks independent
families, verified Gold or rights, keep the study closed. The public TAT-QA
development contexts still lack custodian-verified original report IDs.
The [formal holdout](../../docs/research/HOLDOUT.md) remains sealed pending
source verification and independent authorization.

The private `product/curation/` directory contains workspaces, the immutable
`releases/public-imports/<digest>.json` ledger and the transactional
`benchmark-suites.sqlite3` registry. Preserve these together. A failed suite
freeze leaves no new family, pool, membership or suite rows. Private input
ledgers remain available for review. Only selected development documents
reach the standalone catalog. Renaming, splitting or revising a sealed suite
retains its existing pool.

### Restore a custody home

SQLite schema version 5 binds each reported quotation to its import and
independent source evidence. It pairs the registry with
`product/curation-checkpoint.sqlite3`. The checkpoint stores a random
generation value only. Both databases advance together in one SQLite
transaction. Use the default rollback journal and keep both on the same
filesystem. Stop all writers before backing up or restoring the whole
home, including the checkpoint, private curation directory, development
catalog, plan batches and run records. Preserve the matching control-plane
database and its consumption records separately.

A missing generation or a mismatched pair blocks use. On each open the
registry also checks the surviving publication records. Every managed
batch must reference its exact suite key, revision and manifest digest.
A matching public projection in the private and standalone catalogs must
belong to a registered development suite and family. These checks detect
a matching pair restored from before one of those publications. See the
[restore tests](../tests/rag_eval_platform/test_registry_restore.py).

Neither listing conflicts nor resubmitting the original import repairs
lost history. Preserve the damaged copy. The custodian must reconcile
the backup against the independent
audit trail, including subsequent exposure reports, reviews, family and
pool assignments and consumed allowances. Restore the matching files together,
check `suite-conflicts`, and verify the original manifest digests and pool
identities before resuming. A matching pair alone cannot detect a rollback
of the entire home. A new home, empty database or older schema cannot attest
to past isolation. Keep access sealed whenever the evidence is incomplete.

### Hand off a managed plan

Follow the [managed workflow](../../control-plane/README.md#从空目录准入)
in an isolated controlled home. Use `init --managed` for initial setup,
then `import-public --managed` and `verify-suite --managed`. For synthetic
development fixtures, `quick-demo --managed --build-only` prepares the
two suites. Keep the preview and its Gold private.

`managed-deploy` freezes the Worker and model bindings. Set `dimensions` to
the model's vector length (1 to 65,536) on both the Python `models.embedding`
entry and the Java gateway embedding route. Omit it on the generation route.

For a managed development example, use the QASPER demo's `manifest_digest`
as `MANIFEST`, the operator's `deployment_digest` as `DEPLOYMENT` and the
researcher's subject as `OWNER`.

```bash
.venv/bin/rag-eval --home "$MANAGED_HOME" create-suite-plans quick-demo-qasper 6 \
  --digest "$MANIFEST" --deployment "$DEPLOYMENT" --owner "$OWNER" \
  --seed 17 --repetitions 1
```

Supply `--owner` for development only. The batch binds the scorer digest,
execution seed and repetition count. A changed seed or scorer creates
a separate batch while the suite and its exposure history stay fixed.

Publishing a sealed batch through `POST /api/v1/suites` grants no access.
Record the returned `suite_id` and `batch_id` for registration. Each new study
needs independent approval and shares the existing pool limits. Before
approving a formal study, verify each source and compare its independent
family count with the registered minimum. Synthetic rehearsals support
descriptive results only.
