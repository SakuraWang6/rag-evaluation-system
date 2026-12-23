package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.Set;
import java.util.UUID;
import java.util.stream.StreamSupport;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;

/** All methods run under the current job's transaction and row lock. */
@Component
class Checkpoints {
    record Attempt(UUID checkpoint, UUID attempt, boolean permitted) {}

    private final JobStore store;
    private final JdbcTemplate jdbc;

    Checkpoints(JobStore store) {
        this.store = store;
        this.jdbc = store.jdbc;
    }

    Attempt start(Job job, JsonNode body) {
        require(job.status().equals("RUNNING"), 409, "JOB_NOT_RUNNING");
        String caseId = field(body, "case_id");
        String binding = digest(body, "binding_digest");
        int repetition = body.path("repetition").intValue();
        long seed = body.path("seed").longValue();
        JsonNode plan = job.plan();
        require(body.path("repetition").isInt() && repetition > 0 && repetition <= plan.path("repetitions").intValue()
                && body.path("seed").isIntegralNumber() && body.path("seed").canConvertToLong()
                && seed == plan.path("seed").longValue() + (repetition - 1)
                && StreamSupport.stream(plan.path("case_ids").spliterator(), false)
                    .anyMatch(item -> caseId.equals(item.textValue())),
                409, "CASE_NOT_IN_PLAN");

        UUID checkpoint = UUID.randomUUID();
        UUID attempt = UUID.randomUUID();
        var prior = jdbc.queryForList("""
                SELECT c.* FROM eval_case_checkpoints c JOIN eval_runs r USING (run_pk)
                WHERE r.job_id = ? AND repetition = ? AND case_id = ?
                """, job.id(), repetition, caseId);
        if (!prior.isEmpty()) {
            var row = prior.getFirst();
            require(binding.equals(row.get("binding_digest")), 409, "CHECKPOINT_CONFLICT");
            checkpoint = (UUID) row.get("checkpoint_id");
            if (!"FAILED".equals(row.get("status")) || !"NOT_DISPATCHED".equals(row.get("reason_code"))) {
                // A lost response cannot authorize another inference.
                return new Attempt(checkpoint, (UUID) row.get("attempt_id"), false);
            }
        }

        var counts = jdbc.queryForMap("""
                SELECT count(*) FILTER (WHERE status = 'IN_FLIGHT') AS active,
                       count(*) FILTER (WHERE status = 'UNKNOWN'
                          OR (status = 'IN_FLIGHT' AND lease_epoch <> ?)) AS pending
                FROM eval_case_checkpoints JOIN eval_runs USING (run_pk) WHERE job_id = ?
                """, job.epoch(), job.id());
        require((long) counts.get("pending") == 0, 409, "RECONCILIATION_REQUIRED");
        store.acquireCase(job, (long) counts.get("active"));
        if (prior.isEmpty()) {
            jdbc.update("""
                    INSERT INTO eval_case_checkpoints (checkpoint_id, run_pk, repetition, case_id, seed, attempt_id,
                        lease_epoch, binding_digest, status)
                    SELECT ?, run_pk, ?, ?, ?, ?, ?, ?, 'IN_FLIGHT' FROM eval_runs WHERE job_id = ?
                    """, checkpoint, repetition, caseId, seed, attempt, job.epoch(), binding, job.id());
        } else {
            jdbc.update("""
                    UPDATE eval_case_checkpoints SET attempt_id = ?, lease_epoch = ?, status = 'IN_FLIGHT',
                        reason_code = NULL, evidence_digest = NULL, updated_at = now(), version = version + 1
                    WHERE checkpoint_id = ? AND status = 'FAILED' AND reason_code = 'NOT_DISPATCHED'
                    """, attempt, job.epoch(), checkpoint);
        }
        store.audit("engine", job.id(), "ATTEMPT", "ALLOW", null, attempt, binding);
        store.event(job, "IN_FLIGHT");
        return new Attempt(checkpoint, attempt, true);
    }

    void receipt(Job job, UUID attempt, JsonNode body) {
        String status = field(body, "status");
        require(Set.of("UNKNOWN", "VERIFIED", "FAILED").contains(status), 422, "INVALID_STATUS");
        var rows = jdbc.queryForList("""
                SELECT c.* FROM eval_case_checkpoints c JOIN eval_runs r USING (run_pk)
                WHERE r.job_id = ? AND attempt_id = ?
                """, job.id(), attempt);
        require(rows.size() == 1, 409, "ATTEMPT_NOT_FOUND");
        var row = rows.getFirst();
        require(digest(body, "binding_digest").equals(row.get("binding_digest")), 409, "CHECKPOINT_CONFLICT");
        boolean verified = status.equals("VERIFIED");
        String receipt = verified ? digest(body, "receipt_digest") : null;
        String ref = verified ? field(body, "receipt_ref") : null;
        if (verified) {
            require(ref.equals("managed/" + job.runId() + "/receipts/" + attempt + ".json"), 409, "CHECKPOINT_CONFLICT");
        }
        if ("VERIFIED".equals(row.get("status"))) {
            require(verified && receipt.equals(row.get("receipt_digest")) && ref.equals(row.get("receipt_ref")),
                    409, "CHECKPOINT_CONFLICT");
            return;
        }
        require("IN_FLIGHT".equals(row.get("status")) || verified && "UNKNOWN".equals(row.get("status"))
                && receipt.equals(row.get("evidence_digest")), 409, "CHECKPOINT_CONFLICT");

        String reason = switch (status) {
            case "UNKNOWN" -> "OUTCOME_UNKNOWN";
            case "FAILED" -> "GATEWAY_REJECTED";
            default -> null;
        };
        jdbc.update("""
                UPDATE eval_case_checkpoints SET status = ?, reason_code = ?, receipt_ref = ?, receipt_digest = ?,
                    updated_at = now(), version = version + 1 WHERE attempt_id = ?
                """, status, reason, ref, receipt, attempt);
        store.releaseCase(job);
        if (verified) {
            jdbc.update("""
                    UPDATE eval_jobs SET completed = completed + 1, version = version + 1, updated_at = now()
                    WHERE job_id = ?
                    """, job.id());
            store.event(job, "VERIFIED", (String) row.get("case_id"), (Integer) row.get("repetition"));
        } else {
            store.stop(job, status.equals("UNKNOWN") ? "NEEDS_REVIEW" : "FAILED", reason);
        }
    }

    void publish(Job job) {
        if (job.status().equals("PUBLISHING")) {
            return;
        }
        complete(job);
        jdbc.update("""
                UPDATE eval_jobs SET status = 'PUBLISHING', version = version + 1, updated_at = now() WHERE job_id = ?
                """, job.id());
        store.event(job, "PUBLISHING");
    }

    private void complete(Job job) {
        // Compare each frozen case, repetition and seed, including for an out-of-lease review.
        require(job.total() == job.completed() && jdbc.queryForObject("""
                SELECT count(*) = ? FROM eval_runs r JOIN eval_case_checkpoints c USING (run_pk)
                JOIN eval_jobs j USING (job_id) JOIN job_admissions a USING (admission_id)
                WHERE r.job_id = ? AND c.status = 'VERIFIED'
                    AND c.repetition BETWEEN 1 AND (a.expected->>'repetitions')::integer
                    AND c.seed = (a.expected->>'seed')::bigint + (c.repetition - 1)
                    AND jsonb_exists(a.expected->'case_ids', c.case_id)
                """, Boolean.class, job.total(), job.id()), 409, "CHECKPOINTS_INCOMPLETE");
    }

    void reconcile(Job job, JsonNode body) {
        require("NEEDS_REVIEW".equals(job.status()) && !job.leased() && store.publicationStarted(job),
                409, "PUBLICATION_REVIEW_REQUIRED");
        complete(job);
        project(job, body);
    }

    void artifact(Job job, JsonNode body) {
        require(job.status().equals("PUBLISHING"), 409, "PUBLISH_REQUIRED");
        project(job, body);
    }

    private void project(Job job, JsonNode body) {
        String artifact = digest(body, "artifact_digest");
        String reference = field(body, "artifact_ref");
        String prefix = "runs/" + job.runId() + "/";
        JsonNode metrics = body.path("metrics");
        require("completed".equals(field(body, "record_state"))
                && (prefix + "run-record.json").equals(field(body, "record_ref"))
                && (prefix + "artifact-v2/artifact.json").equals(reference)
                && metrics.isArray() && !metrics.isEmpty(), 409, "ARTIFACT_INVALID");
        UUID run = jdbc.queryForObject("""
                UPDATE eval_runs SET record_state = 'completed', artifact_ref = ?, artifact_digest = ?,
                    verified_at = clock_timestamp(), version = version + 1, updated_at = now()
                WHERE job_id = ? AND run_id = ? AND record_state = 'running' RETURNING run_pk
                """, UUID.class, reference, artifact, job.id(), job.runId());
        for (JsonNode metric : metrics) {
            String status = field(metric, "status");
            JsonNode value = metric.path("value");
            JsonNode observed = metric.path("observed_count");
            JsonNode total = metric.path("total_count");
            require(observed.isInt() && total.isInt() && observed.intValue() >= 0
                    && observed.intValue() <= total.intValue() && total.intValue() == job.total()
                    && ("unavailable".equals(status) && value.isNull()
                        || "observed".equals(status) && value.isNumber() && Double.isFinite(value.doubleValue())),
                    409, "ARTIFACT_INVALID");
            jdbc.update("""
                    INSERT INTO eval_run_metrics_index (run_pk, artifact_digest, metric_id, descriptor_digest,
                        status, value, observed_count, total_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, run, artifact, field(metric, "metric_id"), digest(metric, "descriptor_digest"),
                    status, value.isNull() ? null : value.doubleValue(), observed.intValue(), total.intValue());
        }
        store.stop(job, "COMPLETED", null);
    }
}
