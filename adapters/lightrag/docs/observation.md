# LightRAG Native DOCX Observation

## Boundary

The proof chain below covers a managed Worker. In direct-service mode the
index already exists. The Worker records that ingestion did not occur and
returns answer-only observations, without certifying a link between external
chunks and the Benchmark. See the [connection guide](../README.md).

```text
Original DOCX bytes
  -> LightRAG native upload / parser / chunker / index
  -> persisted native chunk catalog
  -> one LightRAG query with trace observation enabled
  -> Adapter validation and canonical projection
  -> AdapterRunResultV2 / UnifiedTrace
```

The Adapter consumes runtime state plus the Platform-produced Canonical
Catalog. It does not consume Gold, modify the question, inject evaluation
candidates, reorder results, rewrite context or issue a second query.

## Ingestion proof

`prepare` accepts one checksum-pinned DOCX and a resolved configuration. After
native ingestion, the Adapter freezes:

- native document and chunk IDs;
- exact chunk content and SHA-256;
- native parser lineage and digest;
- parser and chunker identities;
- persisted metadata digest;
- Original DOCX and Canonical Catalog digests; and
- the actual index fingerprint and receipt.

Source bytes are verified before ingestion. Stored content and lineage are
checked again when the provenance map is built. Missing or inconsistent
identity fails closed; it is not reconstructed from a semantic match.

## Canonical coverage

Mapping uses native lineage first, then a deterministic verified crosswalk.
Direct edges bind source identity, structural locator, canonical witness,
runtime content and lineage receipt. Duplicate text is only a witness after a
unique structural selection; it is never the selector.

The crosswalk can project:

1. a verified paragraph to its canonical text-span child; and
2. verified physical table cells to logical-cell and table extents.

Table extents are sets of physical-cell atoms. This supports one chunk covering
multiple evidence objects, several chunks jointly covering a logical cell,
split rows, and horizontal/vertical merge footprints. Partial edges remain
partial until their verified union covers the complete extent.

Every positive edge has a content-bound receipt. Forward edges and reverse
mapping records must round-trip exactly. Objects the Adapter cannot prove stay
in the Benchmark and make only the affected metrics unavailable.

## Stage profile

Candidate, ranked and final-context items retain exact native ID, rank,
content, score and provenance references. A pure native filter/reorder declares
`identity_subset`.

Structured exact-ID behavior can introduce items not present in the raw hook.
When that relation cannot be proved, candidate observation is partial and the
candidate-to-ranked transition is `unobservable`. Ranked and context stages
may still be evaluated independently.

The four graph modes use a `verified_derivation` transition into context.
An unchanged chunk carries an `identity_subset` receipt with matching source
and output IDs and content hashes. A graph statement can have a verified
derivation from ranked chunks while its canonical coverage remains unknown.
The adapter checks the exact rendered JSON line and its native source IDs.
It never copies the sources' evidence edges to generated text. A missing,
truncated or unranked source leaves the statement in the context diagnostics
and the stage partial. The diagnostics retain the selected and dropped
chunks, retained and dropped statements, policy, budgets and rendered context.

A complete observed search with no hits and a verified reverse map can prove
zero recall. A missing retrieval hook, incomplete provenance or an unproved
derived output cannot prove a miss. In those cases the affected metrics stay
`unavailable`. An absent prompt stays unobserved, including a retrieval-only
request which never rendered an answer prompt.

## Registered prepared indexes

The [Python store](../../../platform/src/rag_eval/runs/index_snapshots.py)
uses source bytes and the build configuration for lookup. It also pins the
original build receipt and the digest of a sorted file manifest per registered
round. A second build with identical inputs can produce different graph bytes.
Each mount verifies the original receipt and files, copies the index into a
fresh Worker directory and rechecks its digest. A Worker opens the isolated
copy, verifies the target and model identities and rebuilds the observation
map from the persisted native chunk catalog. Cache files are excluded.

Artifact 2.0 retains one ingestion receipt per round. A mounted receipt
records zero ingested documents and binds the original receipt digest,
source Run and round. Only the controller can read saved case checkpoints.
It validates completed cases against the plan, seed, source build, runtime
and case bytes before resuming. An uncertain in-flight query blocks replay.
Each A/B arm still has its own Worker and query results.

## Neutrality and conformance

The result is built from the same native response returned to the Platform.
Observation checks native identity, rank, content and score without replacing
them. A tracing failure becomes `failed` or `corrupted`; it does not trigger a
second query or a guessed result.

Adapter tests cover original-DOCX upload, source drift, catalog and lineage
receipts, duplicate text, one-to-many and many-to-one evidence mapping,
split/merged tables, complete/partial stages and one-query neutrality. The
result also passes the shared Adapter TCK.
