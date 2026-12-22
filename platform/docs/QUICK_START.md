# Native v2 Quick Start

## Start the local application

Install the Platform and WebUI dependencies. From `platform/`, run:

```bash
# One-time setup from the evaluation-system root:
# uv sync --locked --python 3.12.12 --all-packages --extra test
# From platform/:
mise exec -- ./scripts/start-local.sh
```

The local Platform uses the existing `evaluation-system/.venv` (uv-managed
Python 3.12.12). Node 24.12.0 is selected by the parent `mise.toml`.
The local LightRAG worker uses `rags/LightRAG/.venv` (Python 3.11.15,
repository fork 1.5.7), independently of the registry LightRAG contract in
the Platform workspace. Restore that worker and its optional local service
capabilities from the LightRAG repository with:

```bash
uv sync --locked --python 3.11.15 --extra api --extra test \
  --group local-services --group smart-heading-models
```

For daily use, keep the maintained startup scripts above; they use the restored
virtual environments directly. For an ad hoc Python command, use `uv run
--no-sync python ...` in the relevant repository. When rebuilding or explicitly
synchronizing an environment, keep all the flags in its restore command above;
a base-only sync does not restore the API, test and local-service capabilities.

These groups preserve the local PostgreSQL/reranker packages and the pinned
native DOCX language models. Select that interpreter when saving a
Platform-managed LightRAG connection. Saving a changed interpreter clears
previous connection-readiness results; run Test connection again before an
actual evaluation.

Open `http://127.0.0.1:4178`. The API defaults to
`http://127.0.0.1:8765/api/v1`.

## Create and evaluate a Benchmark

1. Choose **Create from document** and upload one DOCX.
2. Inspect Canonical analysis and the full discovered-target census. Generate
   only admitted targets, resolve candidate questions/answers/evidence, review
   alternative Gold candidates, and submit an exact-payload Human PASS.
3. Seal an immutable Benchmark Release.
4. Choose **Add RAG system**, select LightRAG or RAG-Anything, choose the
   connection mode, save it and run **Test connection**.
5. Choose **New evaluation**, select the Release and RAG system, then resolve
   the generation model, embedding model and query settings.
6. Review the expanded configuration and choose **Confirm and run**.
7. Open the Run to inspect Artifact integrity, metric availability, cases,
   evidence flow and proof-gated failure attribution.

The Platform rejects the request before queueing if the Release does not bind
one Original DOCX, the System/Worker profile is unresolved, query or resource
configuration is incomplete, or a non-native input route is requested.

LightRAG supports two connection modes. **Platform-managed Worker** starts an
isolated run-scoped LightRAG service, ingests the Release DOCX, and can prove
canonical retrieval/evidence provenance when observation validation succeeds.
**Existing LightRAG URL** starts only a local Worker bridge and treats the
external index and models as service-owned. It never uploads, deletes,
restarts, or rewrites that service. Direct runs are therefore answer-only by
default: answer metrics may be observed, while retrieval, context,
evidence-jump, model identity, and canonical provenance claims remain
explicitly unavailable. The connection test performs one read-only `/health`
request and no query.

## Interpret results

- `observed` and numeric zero mean the metric was proved and its value is zero.
- `unavailable` means the exact value could not be proved; it is not zero.
- `truncated` may still support an `@K` metric when the verified prefix reaches
  K.
- `partial`, `unsupported`, `unobserved`, `failed` and `corrupted` preserve
  different observation meanings.
- Comparison requires equal persisted metric descriptor digests.

The WebUI reads these facts from Artifact 2.0 and does not rescore a Run.

## Common failures

- **Connection test fails:** verify the selected Worker environment contains
  the Adapter, Platform package and pinned RAG runtime.
- **Model identity is rejected:** resolve an immutable model/revision digest;
  a display name or mutable tag is not a formal identity.
- **A metric is unavailable:** inspect the stage status, proved prefix and
  provenance diagnostics. Do not increase a displayed value manually.
- **Artifact is corrupted:** use `rag-eval verify-run RUN_ID`; repair the
  execution source and create another Run rather than rewriting the Artifact.
- **Run is not leaderboard eligible:** ensure every case proves every formal
  metric under identical descriptors.

For authoring policy, see [Benchmark Authoring](BENCHMARK_AUTHORING.md). For
system boundaries, see the [Current Architecture](../../docs/architecture/CURRENT_ARCHITECTURE.md).
