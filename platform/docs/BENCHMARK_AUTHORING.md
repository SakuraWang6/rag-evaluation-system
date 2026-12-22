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
