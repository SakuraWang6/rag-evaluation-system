package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.Set;
import java.util.UUID;
import org.springframework.stereotype.Component;

/** Evidence stays inside the trusted services. Operator responses contain only status and pins. */
@Component
class JobReview {
    private final JobStore store;
    private final PythonClient engine;
    private final Checkpoints checkpoints;

    JobReview(JobStore store, PythonClient engine, Checkpoints checkpoints) {
        this.store = store;
        this.engine = engine;
        this.checkpoints = checkpoints;
    }

    void authorize(Job job, Actor actor) {
        require(actor.approver() && !actor.id().equals(job.owner()), 403, "INDEPENDENT_APPROVER_REQUIRED");
        store.checkGrant(job);
    }

    ObjectNode view(Job job) {
        boolean publication = store.publicationStarted(job);
        var proof = inspect(job, publication);
        var result = store.mapper.createObjectNode().put("job_id", job.id().toString())
                .put("version", job.version()).put("reason_code", job.reason())
                .put("study_cancelled", store.cancelled(job));
        var items = result.putArray("attempts");
        var attempts = proof.required("attempts");
        attempts.fields().forEachRemaining(entry -> {
            UUID attempt = uuid(entry.getKey());
            var row = entry.getValue();
            var item = items.addObject().put("attempt_id", attempt.toString())
                    .put("dispatch_evidence", sent(attempt)).put("receipt_state", field(row, "state"))
                    .put("previously_attested", row.path("previously_attested").asBoolean());
            if ("VERIFIED".equals(field(row, "state"))) {
                item.put("evidence_digest", digest(row, "evidence_digest"));
            }
        });
        if (publication) {
            var original = proof.required("publication");
            var item = result.putObject("publication").put("state", field(original, "state"));
            if ("VERIFIED".equals(field(original, "state"))) {
                item.put("artifact_digest", digest(original, "artifact_digest"));
            }
        }
        return result;
    }

    private ObjectNode inspect(Job job, boolean publication) {
        require("NEEDS_REVIEW".equals(job.status()) && !job.leased(), 409, "REVIEW_REQUIRED");
        var request = store.mapper.createObjectNode().put("publication", publication);
        var rows = request.putArray("attempts");
        for (var row : store.checkpoints(job)) {
            if (publication || "UNKNOWN".equals(row.path("status").asText())) {
                rows.add(row);
            }
        }
        var response = engine.review(job, request);
        for (var row : rows) {
            var proof = response.path("attempts").path(field(row, "attempt_id"));
            if ("UNKNOWN".equals(row.path("status").asText())) {
                require(proof.isObject(), 409, "RECEIPT_UNVERIFIED");
                ((ObjectNode) proof).put("previously_attested", row.hasNonNull("evidence_digest"));
            }
        }
        store.checkGrant(job); // expiry during a slow filesystem verification must fail closed
        return response;
    }

    void publication(Job job, JsonNode body) {
        require("NEEDS_REVIEW".equals(job.status()) && !job.leased() && job.completed() == job.total()
                && store.publicationStarted(job), 409, "PUBLICATION_REVIEW_REQUIRED");
        String disposition = field(body, "disposition");
        if ("TERMINATE".equals(disposition)) {
            require(body.size() == 2, 422, "INVALID_REQUEST");
            require(store.jdbc.update("""
                    UPDATE eval_runs SET record_state='quarantined', updated_at=now(), version=version+1
                    WHERE job_id=? AND record_state='running'
                    """, job.id()) == 1, 409, "RUN_CONFLICT");
            store.stop(job, "FAILED", "PUBLICATION_TERMINATED");
            return;
        }
        require("RECONCILE".equals(disposition) && body.size() == 3, 422, "INVALID_DISPOSITION");
        String expected = digest(body, "artifact_digest");
        var original = inspect(job, true).path("publication");
        require("VERIFIED".equals(original.path("state").textValue())
                && expected.equals(original.path("artifact_digest").textValue()), 409, "ARTIFACT_INVALID");
        checkpoints.reconcile(job, original);
    }

    private boolean sent(UUID attempt) {
        // Only a local refusal or a failure to connect excludes an upstream send.
        return store.jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM llm_usage_ledger WHERE attempt_id = ?
                    AND outcome NOT IN ('LOCAL_CONCURRENCY','LOCAL_THROTTLE','CONNECT_FAILED',
                        'CIRCUIT_OPEN','DISPATCH_CANCELLED','QUOTA_UNAVAILABLE','INVALID_TOKEN_OPTIONS'))
                """, Boolean.class, attempt);
    }

    void resolve(Job job, JsonNode body) {
        UUID attempt = uuid(body, "attempt_id");
        String evidence = digest(body, "evidence_digest");
        String disposition = field(body, "disposition");
        require(job.status().equals("NEEDS_REVIEW") && store.jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                    WHERE job_id = ? AND attempt_id = ? AND status = 'UNKNOWN')
                """, Boolean.class, job.id(), attempt), 409, "UNKNOWN_ATTEMPT_REQUIRED");
        if (disposition.equals("TERMINATE")) {
            store.stop(job, "FAILED", "OPERATOR_TERMINATED");
            return;
        }
        require(Set.of("RECEIPT", "NOT_DISPATCHED").contains(disposition), 422, "INVALID_DISPOSITION");
        var proof = inspect(job, false).path("attempts").path(attempt.toString());
        boolean found = disposition.equals("RECEIPT");
        // Losing an attested file after a decision never authorizes a replacement attempt.
        if (proof.path("previously_attested").asBoolean()) {
            require(found && store.jdbc.queryForObject("""
                    SELECT evidence_digest=? FROM eval_case_checkpoints WHERE attempt_id=?
                    """, Boolean.class, evidence, attempt), 409, "RECEIPT_CONFLICT");
        }
        if (found) {
            require("VERIFIED".equals(proof.path("state").textValue())
                    && evidence.equals(proof.path("evidence_digest").textValue()), 409, "RECEIPT_UNVERIFIED");
        } else {
            require("MISSING".equals(proof.path("state").textValue()) && !sent(attempt),
                    409, "NON_DISPATCH_UNPROVEN");
        }
        // Recovery re-verifies the same signed receipt before advancing progress.
        store.jdbc.update("""
                UPDATE eval_case_checkpoints SET evidence_digest = ?, reason_code = ?,
                    status = ?, version = version + 1, updated_at = now() WHERE attempt_id = ?
                """, evidence, disposition, found ? "UNKNOWN" : "FAILED", attempt);
        boolean cancelled = store.cancelled(job);
        if (cancelled && found) {
            String binding = store.jdbc.queryForObject(
                    "SELECT binding_digest FROM eval_case_checkpoints WHERE attempt_id=?", String.class, attempt);
            checkpoints.receipt(job, attempt, store.mapper.createObjectNode().put("binding_digest", binding)
                    .put("status", "VERIFIED").put("receipt_digest", evidence)
                    .put("receipt_ref", "managed/" + job.runId() + "/receipts/" + attempt + ".json"));
        }
        boolean unresolved = store.jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                    WHERE job_id = ? AND status = 'UNKNOWN' AND (evidence_digest IS NULL OR ?))
                """, Boolean.class, job.id(), cancelled);
        if (unresolved) {
            store.stop(job, "NEEDS_REVIEW", "UNKNOWN_ATTEMPT");
        } else if (cancelled) {
            store.stop(job, "CANCELLED", "STUDY_CANCELLED");
        } else {
            store.stop(job, "INTERRUPTED", "RESOLVED");
        }
    }
}
