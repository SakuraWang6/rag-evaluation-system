# Current Native v2 Architecture

## Supported chain

```text
Original DOCX
  -> immutable Benchmark Release
  -> ResolvedRunPlanV2
  -> RAG-native parser / chunker / index
  -> candidate / ranking / final context / answer
  -> AdapterRunResultV2 / UnifiedTrace
  -> Unified Evaluation
  -> Artifact 2.0
  -> standalone Platform API -> WebUI
  or managed report snapshot -> authorized disclosure via Java
```

Both deployments share the same evaluation chain. They reuse the immutable
Benchmark and preserve each target's native chunks.

For [managed LightRAG Mix](../../control-plane/README.md#各阶段的模型调用),
the native server sends model requests to a Worker-local listener. The Worker
attaches the current operation's permit. The Java gateway selects the frozen
provider, supplies credentials and meters each attempt. Snapshot mounts
cannot call models.

## Deployment and authority

```mermaid
flowchart TB
    L[Standalone API] --> E[Python execution and scoring]
    C[Custodian CLI] --> F[Releases and frozen plans]
    F --> E
    R[Researcher and approver] --> I[Trusted identity proxy]
    I --> J[Java 21 admission and scheduler]
    J -->|authorized progress via SSE| I
    J <--> P[(PostgreSQL jobs, grants, events and audit)]
    J <--> S[(Redis notifications, limits and dev cache)]
    J <-->|signed dispatch and receipts| E
    E <-->|Direct Worker 2.0| W[Independent adapter Worker]
    W <-->|native calls| T[Target repository or service]
    W -->|managed operation permit| G[Java model gateway]
    G --> U[Configured model providers]
    G --> P
    G --> S
    E -->|verify and publish atomically| A[(Artifact 2.0)]
    A --> V[Verified Python read views]
    V --> L
    V -->|bound report and live disclosure| J
```

The standalone and managed paths use separate homes. The standalone API can
manage local evaluations without a control plane. A managed home is accessible
only to its custodian and signed internal service. PostgreSQL commits job state
and events together. A Redis notification wakes stream readers, which can
replay the durable sequence after reconnect. Java owns lease epochs, quota
allocation, review, cancellation and the response visibility check. Python
verifies the complete run and its checksums before confirming publication.
[ADR 0005](../decisions/0005-managed-evaluation.md) records these decisions.

A suite fixes the original document families, source dataset and membership.
Each new plan batch covers every member and arm. A registration pins one batch
per suite. New seeds or scorer versions require a new batch and independent
approval against the same allocation pool. The service checks the number of
independent families per domain before granting execution. The [upgrade
procedure](../../control-plane/README.md) requires drained jobs and stopped
replicas. Historical allocations remain spent.

The managed model gateway checks the Worker permit again before each send.
An embedding binding explicitly pins the output dimension. Admission, dispatch
and recovery verify it against the deployed route.
Hybrid uses embedding and generation routes. Closed-Book uses only generation.
For native LightRAG the Worker listener bridges calls originating in the
target subprocess. A mounted B index emits no ingestion inference. The
supplied adapters leave the target repository unchanged.

## Ownership

| Boundary | Authority | Must not own |
| --- | --- | --- |
| Canonical Benchmark | Original DOCX identity, Canonical Catalog, questions, Gold answers, Gold evidence and immutable Release | RAG chunks, Adapter capability or metric availability |
| Observation / Adapter | Native ingest/query invocation, runtime identities, stage observations, provenance and transformation receipts | Gold selection, scoring or failure attribution |
| Unified Evaluation | Gold aggregation, canonical extent coverage, metric availability and proof-gated failure taxonomy | RAG-specific parsing or presentation policy |
| Run / Orchestration | Admission, immutable plan, Worker lifecycle, trace validation, Artifact publication and Run state | A duplicate cache of metrics, trace, Gold or leaderboard status |
| Platform API / WebUI | Verified persisted views and user interaction | Request-time provenance, scoring or failure inference |

The authoritative implementation owners are:

- `rag_eval.authoring`, `rag_eval.canonical` and `rag_eval.datasets` for the
  Benchmark layer;
- `rag_eval.contracts.native`, `rag_eval.contracts.observation` and each
  Adapter package for Worker observation;
- `rag_eval.evaluation.unified` for scoring semantics;
- `rag_eval.runs` and `rag_eval.execution` for plans, records and Artifact 2.0;
- `rag_eval.runs.views`, `rag_eval.api` and `webui/src` for persisted
  presentation.

## Benchmark publication and admission

Authoring starts from DOCX bytes. The Canonicalizer produces a deterministic,
content-addressed Catalog and Conformance report. Reviewers approve questions,
answers and Gold evidence against that Catalog. A formal Release pins the
source, Canonical, case, Gold and validation identities.

Public Run creation resolves the Release before queueing. Admission requires:

- one and only one Original DOCX projection;
- verified Release, source and Canonical digests;
- a resolved System/Adapter/Worker profile;
- complete Platform-owned query configuration;
- evaluation profile and all formal metric descriptors;
- case selection, seed, repetitions and resource limits.

The immutable result is `ResolvedRunPlanV2`. Missing values, explicit nulls,
invalid cutoff ordering, modified Release material or a non-native execution
declaration fail before a RunRecord is created. A native depth below five is
legal; metrics requiring an unproved Top-5 become `UNAVAILABLE`.

## Offline publication package

Bundle 3 is retained only as a private, content-addressed offline package for
transporting and verifying an already frozen Release, Canonical snapshot and
Gold. It has no runtime manifest, runtime question export or runtime loader.
Admission, execution, public schemas and Run summaries do not import or refer
to Bundle 3; a formal Run always resolves the immutable Release directly.

## Adapter discovery and runtime isolation

The [profile registry](../../platform/src/rag_eval/adapters/profiles.py) reads
packaged JSON manifests and, optionally, an operator-controlled directory at
startup. It supplies the same versioned defaults, connection capabilities and
image references to the API, resolver and Docker provider. New installations
start with no connections. A saved connection pins an explicit profile version.
No RAG package is imported to list the profiles.

A local Worker uses the configured Python interpreter and installed packages.
It receives an explicit connection mode and credentials for that mode only.
The Platform never discovers a target checkout, reads its Git state or adds
a sibling directory to the import path. The Worker reports the installed
runtime version, including the resolved commit when distribution metadata
provides one. This identity is separate from the adapter and profile versions.
A direct-service adapter owns its health protocol and index access. Its
readiness cannot certify the remote model or index version.

See the [integration guide](../../adapters/README.md) for the manifest
contract and a model-free example.

## Worker execution

The Platform invokes an isolated Worker through one direct protocol:

```text
prepare(original_docx, resolved_config) -> PreparedSystemV2
query(prepared_system, NativeQueryV2)    -> AdapterRunResultV2
```

`prepare` performs native ingestion for a managed Worker and returns source,
runtime, observation and ingestion-receipt identities. A direct service
connection declares an external pre-existing index and skips ingestion.
Its answer can be reviewed, but index identity, model identity and retrieval
provenance remain unverified. Both modes use the same contracts.
`query` executes the native RAG request once.
The query contains no Gold or scorer policy.

An Adapter may instrument its own runtime to observe catalog, candidate,
ranked and context stages. Instrumentation must be read-only with respect to
the native result. Unsupported or failed observation remains explicit and
cannot be converted into an empty retrieval result.

## Evaluation and publication

The execution authority is atomic:

```text
BenchmarkResolver
  -> AdapterSession
  -> TraceValidator
  -> EvaluationEngine
  -> Artifact staging
  -> checksum and manifest verification
  -> atomic publish
  -> RunRecordV2 completed
```

A Worker or trace error can be persisted as a typed Artifact case with
unavailable metrics when a complete valid Artifact can still be constructed.
Artifact construction or verification failure makes the Run fail.

`RunRecordV2` contains only orchestration identity, state, timestamps, error
and the verified Artifact reference. Artifact 2.0 is the source for Gold,
trace, localization, metrics, judgments at execution time, failure
attribution and leaderboard eligibility. Later
reviews are stored as separate case-bound records in the product layer.

## Read authority

API summary, case, report, comparison and review paths open the RunRecord,
verify its plan and Artifact binding, then read Artifact 2.0. The WebUI renders
the same persisted presentation schema. Neither layer imports an Adapter,
provenance mapper or scorer.

A strict comparison verifies a separate completed run per formal experiment,
the frozen comparison and protocol digests, and the definition, value and
coverage of each primary metric.

For managed studies, both reviewers can inspect the same bounded comparison
of the frozen arms, versions, model bindings, seeds, repetitions and budgets.
This view excludes individual documents, prompts and outputs. During review
of a stopped study the browser refreshes the aggregate status until review
ends. Report reads require authorization. Case reads require a separate live
disclosure bound to the
report and recipient. Each read verifies the registered study, frozen decisions
and Artifact digests. Revocation closes subsequent access. See the
[control-plane API](../../control-plane/README.md) for access and recovery rules.

Missing Run IDs on the standalone API return `404`. A present but invalid Artifact is `corrupted` and
its result content is withheld. No alternate response format or dynamic
projection is attempted.

## Extension rule

A new RAG integration implements the Direct Worker 2.0 lifecycle, emits an
honest `AdapterRunResultV2`, passes the shared Adapter TCK and adds its Worker
profile/lifecycle test. It does not add a Benchmark type, scorer branch,
Artifact variant, result endpoint or WebUI component.

## Executable boundaries

The required CI workflow proves:

- exact Platform collection and Native v2 invariants on Python 3.11.15;
- shared and implementation-specific Adapter conformance;
- checked-in Schema 2.0 equality;
- package build and clean installation;
- model-free lifecycle checks for each supported Worker and the demo manifest;
- persisted-only WebUI tests and production build on Node 24.12.0.

These are the maintained local/CI baselines, not an implicit compatibility
promise for additional Python or Node releases.

The [architecture index](README.md) links each contract that defines these
boundaries.
