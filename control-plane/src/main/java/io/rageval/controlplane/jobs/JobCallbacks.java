package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.security.ExecutionTokens;
import jakarta.servlet.http.HttpServletRequest;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.Set;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.PutMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/internal/v1/jobs/{id}")
class JobCallbacks {
    private static final String MODEL_HEADER = "X-Gateway-Token";
    private final JobStore store;
    private final Checkpoints checkpoints;
    private final ServiceTokens tokens;
    private final ExecutionTokens models;
    private final int leaseSeconds;

    JobCallbacks(JobStore store, Checkpoints checkpoints, ServiceTokens tokens, ExecutionTokens models,
                 @Value("${jobs.lease-seconds:90}") int leaseSeconds) {
        this.store = store;
        this.checkpoints = checkpoints;
        this.tokens = tokens;
        this.models = models;
        this.leaseSeconds = leaseSeconds;
    }

    @PostMapping("/{purpose:admit|heartbeat|attempts|publish}")
    ResponseEntity<ObjectNode> post(@PathVariable UUID id, @PathVariable String purpose, @RequestBody JsonNode body,
                                   HttpServletRequest request) {
        return callback(id, request, purpose, body, null);
    }

    @PutMapping("/attempts/{attempt}/receipt")
    ResponseEntity<ObjectNode> receipt(@PathVariable UUID id, @PathVariable UUID attempt, @RequestBody JsonNode body,
                                      HttpServletRequest request) {
        return callback(id, request, "receipt", body, attempt);
    }

    @PutMapping("/artifact")
    ResponseEntity<ObjectNode> artifact(@PathVariable UUID id, @RequestBody JsonNode body, HttpServletRequest request) {
        return callback(id, request, "artifact", body, null);
    }

    private ResponseEntity<ObjectNode> callback(UUID id, HttpServletRequest request, String purpose, JsonNode body,
                                               UUID attemptId) {
        ServiceTokens.Scope scope;
        try {
            scope = tokens.verify(request.getHeader("Authorization"), purpose, id);
        } catch (GatewayException denied) {
            store.audit("anonymous", id, purpose, "DENY", denied.code(), null, null);
            throw denied;
        }
        return store.transaction("engine", id, purpose, scope.leaseEpoch(), () -> {
            Job job = store.lock(id);
            job.requireCurrent(scope.planDigest(), scope.leaseEpoch());
            store.checkGrant(job);
            require(body.path("lease_epoch").isIntegralNumber() && body.path("lease_epoch").canConvertToLong()
                    && body.path("lease_epoch").longValue() == job.epoch(), 409, "STALE_LEASE");
            require(job.runId().equals(field(body, "run_id")), 409, "RUN_CONFLICT");
            ObjectNode reply = store.mapper.createObjectNode();
            var response = ResponseEntity.ok();
            switch (purpose) {
                case "admit" -> {
                    require(Set.of("PREPARING", "RECOVERING").contains(job.status()), 409, "INVALID_PHASE");
                    if ("sealed_test".equals(job.plan().path("split").asText())) {
                        require(store.jdbc.queryForObject("""
                                SELECT EXISTS (SELECT FROM eval_jobs j
                                  JOIN sealed_test_grants g USING (grant_id,registration_id,suite_id)
                                  JOIN grant_arms a USING (grant_id,arm_id)
                                  WHERE j.job_id=? AND a.config_digest=?)
                                """, Boolean.class, id, Job.digest(job.plan(),"config_digest")),
                                403, "SEALED_GRANT_REQUIRED");
                    }
                    require(job.registrationId().equals(Job.uuid(body, "registration_id"))
                            && (job.grantId() == null ? body.path("grant_id").isNull()
                                : job.grantId().equals(Job.uuid(body, "grant_id"))), 403, "INVALID_SCOPE");
                    // Cancel/terminate can now find this run even if the acceptance reply is lost.
                    store.bind(job, job.runId());
                    store.audit("engine", id, "ADMIT", "ALLOW", null, null, job.planDigest());
                }
                case "heartbeat" -> heartbeat(job, body, response, reply);
                case "attempts" -> {
                    var attempt = checkpoints.start(job, body);
                    reply.put("permitted", attempt.permitted()).put("checkpoint_id", attempt.checkpoint().toString())
                            .put("attempt_id", attempt.attempt().toString());
                    if (attempt.permitted() && !job.models().isEmpty()) {
                        // Warmup and query share RUNNING. Starting an attempt closes the preparation permit.
                        if (job.lightRagMix()) {
                            store.jdbc.update("UPDATE eval_jobs SET version=version+1,updated_at=now() WHERE job_id=?", id);
                        }
                        response.header(MODEL_HEADER, models.issue(job.permit("query", attempt.checkpoint(),
                                field(body, "case_id"), attempt.attempt(),
                                modelExpiry(job, Instant.now().plusSeconds(leaseSeconds)),
                                body.required("repetition").intValue(), null)));
                    }
                }
                case "receipt" -> checkpoints.receipt(job, attemptId, body);
                case "publish" -> checkpoints.publish(job);
                case "artifact" -> checkpoints.artifact(job, body);
                default -> throw new IllegalArgumentException("Unknown callback");
            }
            return response.body(reply);
        });
    }

    private void heartbeat(Job job, JsonNode body, ResponseEntity.BodyBuilder response, ObjectNode reply) {
        String phase = field(body, "phase");
        store.bind(job, job.runId());
        if (Set.of("NEEDS_REVIEW", "INTERRUPTED", "FAILED", "CANCELLED").contains(phase)) {
            String reason = body.path("reason_code").asText(phase);
            require(reason.matches("[A-Z0-9_]{1,64}"), 422, "INVALID_REASON");
            require(!job.status().equals("PUBLISHING") || !phase.equals("CANCELLED"), 409, "CANNOT_CANCEL");
            if (phase.equals("FAILED") || phase.equals("CANCELLED")) {
                store.jdbc.update("""
                        UPDATE eval_runs SET record_state = lower(?), updated_at = now(), version = version + 1
                        WHERE job_id = ? AND record_state IN ('pending','running')
                        """, phase, job.id());
            }
            store.stop(job, phase, reason);
            return;
        }

        require(job.status().equals("PUBLISHING") ? phase.equals("PUBLISHING")
                : phase.equals("PREPARING") || phase.equals("RUNNING"), 409, "INVALID_PHASE");
        if (body.hasNonNull("runtime_digest")) {
            Job.digest(body, "runtime_digest");
        }
        boolean changed = !job.status().equals(phase);
        boolean preparation = body.hasNonNull("model_phase") && job.lightRagMix();
        if (preparation) {
            // A replacement lease must re-mount the index before reconciling a prior lease's durable receipts.
            require(!store.jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING(run_pk)
                      WHERE job_id=? AND status='IN_FLIGHT' AND lease_epoch=?)
                    """, Boolean.class, job.id(), job.epoch()), 409, "INVALID_PHASE");
        }
        var expiry = store.jdbc.queryForList("""
                UPDATE eval_jobs SET lease_until = clock_timestamp() + make_interval(secs => ?), status = ?,
                    version = version + ?, updated_at = now()
                WHERE job_id = ? AND lease_until > clock_timestamp() RETURNING lease_until
                """, OffsetDateTime.class, leaseSeconds, phase, changed || preparation ? 1 : 0, job.id());
        require(!expiry.isEmpty(), 409, "STALE_LEASE");
        Instant until = expiry.getFirst().toInstant();
        if (changed) {
            store.event(job, phase);
        }
        store.audit("engine", job.id(), phase, "ALLOW", null, null, body.path("runtime_digest").textValue());
        reply.put("lease_until", until.toString());

        if (body.hasNonNull("model_phase")) {
            String modelPhase = field(body, "model_phase");
            require(modelPhase.equals("ingestion") && phase.equals("PREPARING")
                    || modelPhase.equals("warmup") && phase.equals("RUNNING")
                    && job.policy().path("warmup_queries").intValue() > 0, 409, "INVALID_PHASE");
            boolean warmup = modelPhase.equals("warmup");
            Integer repetition = coordinate(body, "repetition", job.plan().required("repetitions").intValue(),
                    job.lightRagMix());
            Integer index = coordinate(body, "warmup_index", warmup ? job.policy().path("warmup_queries").intValue() : 0,
                    warmup && job.lightRagMix());
            require(index == null || repetition != null, 422, "INVALID_MODEL_COORDINATE");
            // Mounting a source snapshot must not grant a second ingestion budget.
            boolean mount = job.lightRagMix() && !warmup && !job.id().toString().equals(
                    job.policy().path("index_snapshot").path("source_job_id").asText());
            if (!job.models().isEmpty() && !mount) {
                var current = preparation ? store.lock(job.id()) : job;
                response.header(MODEL_HEADER, models.issue(
                        current.permit(modelPhase, null, null, null, modelExpiry(current, until), repetition, index)));
            }
        }
    }

    private Instant modelExpiry(Job job, Instant leaseExpiry) {
        // One native RPC spans many heartbeats. The signed outer limit is the
        // earliest grant expiry. Every dispatch still requires a live matching
        // lease, phase and preparation version or open query attempt.
        if (!job.lightRagMix()) {
            return leaseExpiry;
        }
        return store.jdbc.queryForObject("SELECT min(expires_at) FROM job_grants WHERE registration_id=?",
                OffsetDateTime.class, job.registrationId()).toInstant();
    }

    private static Integer coordinate(JsonNode body, String key, int limit, boolean required) {
        if (!body.has(key) && !required) {
            return null;
        }
        var value = body.path(key);
        require(value.isInt() && value.intValue() > 0 && value.intValue() <= limit, 422, "INVALID_MODEL_COORDINATE");
        return value.intValue();
    }
}
