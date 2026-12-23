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

For an offline example, save the following as `metadata.json` in a private
working directory. These values describe the bundled synthetic paper only.

```json
{
  "dataset": "qasper",
  "revision": "synthetic-1",
  "source_sha256": "4c8dd276a9cab8d92829fbd662152b8efa1c37ec1f69a1fe85779418e466f118",
  "license": "Original synthetic example",
  "distribution_terms": "May be redistributed with this development demo.",
  "source_split": "dev",
  "annotations_available": true,
  "reviewer": "quick-demo-fixture"
}
```

From the repository root, preview the proposed cases, answers, evidence
paths, source mapping and losses. Supply a new output path for each preview.
The preview file contains Gold and must stay with the custodian.

```bash
SOURCE=platform/src/rag_eval/resources/quick-demo/qasper.json
.venv/bin/rag-eval import-public "$SOURCE" --metadata metadata.json --review-output review.json
```

Check every admitted case and exclusion before running a system. For your
own sources, supply the reviewing custodian's identity and actual terms. The
`public_projection` profile binds that attestation to the exact Case and Gold,
including source, conversion and Canonical identities. It keeps the existing
generated-candidate quality gate separate. Imported ledger actions use a
fixed replay epoch. The release and suite record their real publication
times outside the reproducible digest.

```bash
REVIEW=$(.venv/bin/python -c 'import json; print(json.load(open("review.json"))["import"]["digest"])')
.venv/bin/rag-eval import-public "$SOURCE" --metadata metadata.json --review-digest "$REVIEW" \
  --suite-key papers --revision 1 --split dev
.venv/bin/rag-eval verify-suite papers 1
```

Pass `--digest SHA256` to verify a suite against a previously recorded
`manifest_digest`. A conflicting publication under the same key and revision
fails. Use a new revision for changes. Repeating an identical import is safe.

### Supported projections

New imports use `public-docx-projection/2`. Reverification checks the pinned
source, eligibility and Gold again, including for older imports. Publish a new
suite revision after corrections. The bundled demo uses revision 2 to preserve
existing revision 1 suites and runs.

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
  Numeric answers require a unit or currency and a scale (`ones`, `thousand`,
  `million`, `billion`, `trillion` or `percent`). Counts use `ones` by default.
  Numeric multi-span sets are held for review. Declared scales, table headers,
  the question and the exact quoted amount must agree. Supporting prose may
  round a table value in another scale. All cited evidence still has to
  agree on the currency. The importer checks signed operands and the exact
  result of arithmetic using decimal literals,
  parentheses and the four basic operations. Unsupported derivations and
  division by zero go to review. Source code is never executed. The derivation
  stays on the scoring side.
- See the synthetic [paper](../src/rag_eval/resources/quick-demo/qasper.json)
  and [financial report](../src/rag_eval/resources/quick-demo/tatqa.json).
  Both formats support document-level `family_aliases`. These are platform
  projections. They measure one DOCX per run and have no official leaderboard
  interpretation.

### Reserve families before development

An excluded source can still link multiple families. A damaged projection
keeps its readable identifiers and requires review. Repair and reimport the
source before partitioning, freezing or recording development contact.

Numeric scorer `typed-answer` 1.5 reads the sign, magnitude and currency of
each amount together, converts compatible scales to the Gold unit and applies
the declared tolerance. A denominator changes the unit. Percentage points
differ from percentages. Negations and competing values require review.
Each judgment records the scorer version and source digest.

A scorer change creates new experiment IDs for `quick-demo` and new plan
batches for `create-suite-plans`. The suite revision stays fixed when its
source and projection are unchanged. Historical runs retain the original
plans and verdicts. Recheck earlier imports against the current eligibility
rules before use. A projection that fails verification must be reviewed
and reimported before it can enter a new suite.

Register previously exposed sources even if their questions lack Gold. Use
`import-public FILE --metadata META --record-development-contact`. For a new
labeled file with enough independent families, reserve an internal holdout
before anyone uses the remaining development cases.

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
families, verified Gold or rights, keep the study closed.

The private `product/curation/` directory contains workspaces, the immutable
`releases/public-imports/<digest>.json` ledger and the transactional
`benchmark-suites.sqlite3` registry. Preserve these together. A failed suite
freeze leaves no new family, pool, membership or suite rows. Private input
ledgers remain available for review. Only selected development documents
reach the standalone catalog. Renaming, splitting or revising a sealed suite
retains its existing pool. The opaque pool key and policy digest identify
the future grant ledger with default batch and per-configuration limits of
one each. Suite publication itself grants no execution access.
