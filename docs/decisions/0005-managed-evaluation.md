# ADR 0005 · Managed execution and disclosure

Accepted on 2026-12-23. Extends [ADR 0004](0004-native-v2-only-convergence.md) with an optional managed deployment. The Direct Worker 2.0 and Artifact 2.0 contracts remain in force.

## Context

A standalone evaluation can run under a single operator. A held-out comparison needs an independent custodian, researcher and approver. Each controls different actions. The execution budget can be spent before the first answer is available. A network timeout can leave a billable request in flight. A completed file can still await reconciliation. Seeing progress must never confer permission to inspect a response.

## Decision

**Keep one evaluator.** Python owns document-family partitioning, immutable Releases, plans, Canonical coordinates, Gold, scoring and publication. It launches an isolated adapter Worker with the original DOCX, queries and permitted configuration. A target repository owns its parser, index, retrieval and generation logic. The platform records version and source identities. The target never receives the reference answers or the control-plane service key.

**Make Java the managed admission authority.** A trusted proxy strips incoming identity headers and authenticates the caller. A development admission is scoped to a researcher and a verified development plan. For a sealed study, the custodian provides a verified suite matrix. The researcher previews and freezes the registration. Independent approval locks affected pools in order, allocates batch and arm slots and records a grant in the same transaction. A replay returns the original decision. Cancellation, revocation and failures preserve allocated slots. Registration, execution and disclosure are separate decisions with an append-only audit trail.

**Meter physical attempts.** Only the managed Java gateway holds provider credentials. Model, version, stage, run, lease and operation constrain each permit. An explicit embedding dimension also binds the plan and index. Each attempt has a durable ledger entry before dispatch. Retry only when non-execution is established and the retry policy permits it. The development cache requires explicit opt-in for a deterministic request within the same owner and plan. Formal latency and sealed runs cannot reuse those responses.

**Persist transitions with progress.** PostgreSQL stores the job queue, leases, attempts, verified checkpoints, event cursors, quotas and audit history. Redis provides wakeups, provider limits and the optional development cache. Loss of a notification does not lose a transition. SSE resumes from a durable cursor and checks visibility on delivery. Sealed progress has its own aggregate cursor. A trace identifier correlates a request through the Worker, gateway and ledger, without putting prompts or identities on metric labels.

**Reconcile across stores.** A higher lease epoch fences out stale writers. Python persists a case receipt before acknowledging it. Java checks the complete authorized attempt set before publication. Python verifies the staged directory and atomically publishes an Artifact, then confirms its binding to the completed RunRecord. Java verifies the reference and digest. A lost acknowledgment requires verification against the same plan and grant. An uncertain call enters review. An operator may accept a verified receipt or establish that dispatch never occurred. A damaged publication can be reconciled or terminated without fabricating a missing attempt.

**Authorize every disclosure.** A completed study first freezes a report against verified originals, verdicts and the registered analysis. A separate disclosure names the report digest, recipient and expiry. Java checks the recipient and current rights, Python redeems a one-time authorization and verifies the originals, and Java rechecks before delivery. An expired or revoked authorization blocks subsequent reads. An authorization to execute grants no right to read Gold or case output.

## Consequences

- Standalone users need neither a database server nor a Java process. Keep their storage separate from managed homes. Deploying the [synthetic Compose demo](../../demo/README.md) conveys no production privileges.
- The two stores cannot commit in one transaction. The system preserves evidence of uncertainty and requires reconciliation. This can delay recovery and avoids silently paying for duplicate work.
- An execution can meet its protocol and still lack the independent documents or coverage required for inference. Publish per-domain limits alongside any approved result. [Study status](../research/HOLDOUT.md) tracks the outstanding prerequisites.
- A Worker process separates runtime dependencies. It still runs trusted code. Operators must vet installations, isolate filesystems, restrict network egress and protect proxy and service credentials.

## Verification

Follow the [control-plane guide](../../control-plane/README.md) and [architecture](../architecture/CURRENT_ARCHITECTURE.md). [ControlledWorkflowTest](../../control-plane/src/test/java/io/rageval/controlplane/ControlledWorkflowTest.java) exercises public admission. [NativeLightRagGatewayIT](../../control-plane/src/test/java/io/rageval/controlplane/NativeLightRagGatewayIT.java) checks the shared index and model ledger. [St024Test](../../control-plane/src/test/java/io/rageval/controlplane/St024Test.java) exercises the complete synthetic matrix. The [benchmark](../../benchmarks/README.md) measures recovery and throughput independently.
