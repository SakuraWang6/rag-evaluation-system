package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;
import static java.nio.charset.StandardCharsets.UTF_8;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.RequestDigest;
import io.rageval.controlplane.gateway.CanonicalJson;
import jakarta.servlet.http.HttpServletRequest;
import java.net.URI;
import java.security.MessageDigest;
import java.util.Objects;
import java.util.Set;
import java.util.UUID;
import java.util.function.Function;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/api/v1/jobs")
class JobsController {
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final JobAdmission admission;
    private final String proxySecret;

    JobsController(JobStore store, JobAdmission admission, @Value("${jobs.proxy-secret:}") String proxySecret) {
        this.store = store;
        this.jdbc = store.jdbc;
        this.admission = admission;
        this.proxySecret = proxySecret;
    }

    @PostMapping
    ResponseEntity<ObjectNode> submit(HttpServletRequest request, @RequestBody JsonNode body) {
        return write(request, null, "submit", body);
    }

    @GetMapping("/{id}")
    ResponseEntity<ObjectNode> status(HttpServletRequest request, @PathVariable UUID id) {
        return authenticated(request, id, "status", actor -> {
            Job job = store.lock(id);
            actor.authorize(job.owner(), job.grantId());
            store.audit(actor.id(), id, "status", "ALLOW", null, null, null);
            return reply(job, false);
        });
    }

    @GetMapping
    ObjectNode list(HttpServletRequest request) {
        return authenticated(request, null, "list", actor -> {
            String cursor = request.getParameter("cursor");
            if (cursor != null) {
                require(cursor.matches("[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}"), 422, "INVALID_CURSOR");
            }
            var jobs = store.find("""
                    WHERE (CASE WHEN ? THEN j.grant_id IS NULL OR a.owner_id <> ?
                                ELSE j.grant_id IS NULL AND a.owner_id = ? END)
                      AND (?::text IS NULL OR j.job_id > ?::uuid)
                    ORDER BY j.job_id LIMIT 101
                    """, actor.approver(), actor.id(), actor.id(), cursor, cursor);
            ObjectNode result = store.mapper.createObjectNode();
            var items = result.putArray("items");
            jobs.stream().limit(100).forEach(job -> items.add(view(job)));
            result.put("next_cursor", jobs.size() > 100 ? jobs.get(99).id().toString() : null);
            store.audit(actor.id(), null, "list", "ALLOW", null, null, null);
            return result;
        });
    }

    @PostMapping("/{id}/{action:cancel|resume|resolve}")
    ResponseEntity<ObjectNode> change(HttpServletRequest request, @PathVariable UUID id,
                                      @PathVariable String action, @RequestBody JsonNode body) {
        return write(request, id, action, body);
    }

    private <T> T authenticated(HttpServletRequest request, UUID id, String operation, Function<Actor, T> work) {
        String secret = Objects.toString(request.getHeader("X-Proxy-Secret"), "");
        String principal = request.getHeader("X-Principal-Id");
        String role = request.getHeader("X-Role");
        boolean trusted = !proxySecret.isBlank() && MessageDigest.isEqual(proxySecret.getBytes(UTF_8),
                secret.getBytes(UTF_8)) && principal != null && !principal.isBlank() && principal.length() <= 256;
        return store.transaction(trusted ? principal : "anonymous", id, operation, () -> {
            require(trusted, 401, "UNAUTHENTICATED");
            require("researcher".equals(role) || "approver".equals(role), 403, "JOB_FORBIDDEN");
            return work.apply(new Actor(principal, "approver".equals(role)));
        });
    }

    private ResponseEntity<ObjectNode> write(HttpServletRequest request, UUID id, String action, JsonNode body) {
        return authenticated(request, id, action, actor -> {
            boolean submit = id == null;
            boolean resolve = action.equals("resolve");
            require(!resolve || actor.approver(), 403, "APPROVER_REQUIRED");
            String key = request.getHeader("Idempotency-Key");
            require(key != null && !key.isBlank() && key.length() <= 256, 400, "IDEMPOTENCY_KEY_REQUIRED");
            String keyDigest = ServiceTokens.digest(key.getBytes(UTF_8));
            String path = "/api/v1/jobs" + (submit ? "" : "/" + id + "/" + action);
            String requestDigest = RequestDigest.sha256("POST " + path, CanonicalJson.bytes(body));
            UUID candidate = submit ? UUID.randomUUID() : id;
            String operation = "jobs." + action;
            int won = jdbc.update("""
                    INSERT INTO idempotency_records (principal_id, operation, key_digest, request_digest, result_ref)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
                    """, actor.id(), operation, keyDigest, requestDigest, candidate.toString());
            Job job;
            if (won == 0) {
                var prior = jdbc.queryForMap("""
                        SELECT request_digest, result_ref FROM idempotency_records
                        WHERE principal_id = ? AND operation = ? AND key_digest = ?
                        """, actor.id(), operation, keyDigest);
                require(requestDigest.equals(prior.get("request_digest")), 409, "IDEMPOTENCY_CONFLICT");
                job = store.lock(UUID.fromString((String) prior.get("result_ref")));
                actor.authorize(job.owner(), job.grantId());
                store.checkGrant(job);
                store.audit(actor.id(), job.id(), "replay", "ALLOW", null, null, null);
                return reply(job, submit);
            }
            if (submit) {
                require(body.size() == 1, 422, "INVALID_REQUEST");
                job = admission.submit(uuid(body, "admission_id"), candidate, actor);
                if (!job.id().equals(candidate)) {
                    jdbc.update("""
                            UPDATE idempotency_records SET result_ref = ?
                            WHERE principal_id = ? AND operation = ? AND key_digest = ?
                            """, job.id().toString(), actor.id(), operation, keyDigest);
                }
            } else {
                job = store.lock(id);
                actor.authorize(job.owner(), job.grantId());
                store.checkGrant(job);
                String etag = request.getHeader("If-Match");
                require(etag != null, 428, "PRECONDITION_REQUIRED");
                require(etag.equals(tag(job)), 412, "PRECONDITION_FAILED");
                require(body.size() == (resolve ? 4 : 1), 422, "INVALID_REQUEST");
                field(body, "reason");
                switch (action) {
                    case "cancel" -> {
                        require(!JobStore.TERMINAL.contains(job.status()) && !jdbc.queryForObject("""
                                SELECT EXISTS (SELECT FROM run_events WHERE job_id = ? AND event_type = 'PUBLISHING')
                                """, Boolean.class, id), 409, "CANNOT_CANCEL");
                        store.stop(job, "CANCELLED", "OPERATOR_CANCELLED");
                    }
                    case "resume" -> {
                        require(job.status().equals("INTERRUPTED"), 409, "CANNOT_RESUME");
                        store.stop(job, "QUEUED", "RESUME_REQUESTED");
                    }
                    case "resolve" -> resolve(job, body);
                    default -> throw new GatewayException(404, "UNSUPPORTED_ROUTE");
                }
                job = store.lock(id);
            }
            store.audit(actor.id(), job.id(), resolve ? field(body, "disposition") : action, "ALLOW",
                    submit ? null : field(body, "reason"), resolve ? uuid(body, "attempt_id") : null,
                    resolve ? digest(body, "evidence_digest") : null);
            return reply(job, submit);
        });
    }

    private void resolve(Job job, JsonNode body) {
        UUID attempt = uuid(body, "attempt_id");
        String evidence = digest(body, "evidence_digest");
        String disposition = field(body, "disposition");
        require(job.status().equals("NEEDS_REVIEW") && jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                    WHERE job_id = ? AND attempt_id = ? AND status = 'UNKNOWN')
                """, Boolean.class, job.id(), attempt), 409, "UNKNOWN_ATTEMPT_REQUIRED");
        if (disposition.equals("TERMINATE")) {
            store.stop(job, "FAILED", "OPERATOR_TERMINATED");
            return;
        }
        require(Set.of("RECEIPT", "NOT_DISPATCHED").contains(disposition), 422, "INVALID_DISPOSITION");
        if (disposition.equals("NOT_DISPATCHED")) {
            // Operator attestation cannot override contradictory dispatch evidence.
            require(!jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM llm_usage_ledger WHERE attempt_id = ?
                        AND outcome NOT IN ('LOCAL_CONCURRENCY','LOCAL_THROTTLE','CONNECT_FAILED',
                            'UPSTREAM_429','UPSTREAM_502','UPSTREAM_503','UPSTREAM_REJECTED',
                            'CIRCUIT_OPEN','DISPATCH_CANCELLED','QUOTA_UNAVAILABLE','INVALID_TOKEN_OPTIONS'))
                    """, Boolean.class, attempt), 409, "NON_DISPATCH_UNPROVEN");
        }
        // RECEIPT remains UNKNOWN until Python re-reads the exact attested object on recovery.
        jdbc.update("""
                UPDATE eval_case_checkpoints SET evidence_digest = ?, reason_code = ?,
                    status = ?, version = version + 1, updated_at = now() WHERE attempt_id = ?
                """, evidence, disposition, disposition.equals("RECEIPT") ? "UNKNOWN" : "FAILED", attempt);
        boolean unresolved = jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                    WHERE job_id = ? AND status = 'UNKNOWN' AND evidence_digest IS NULL)
                """, Boolean.class, job.id());
        store.stop(job, unresolved ? "NEEDS_REVIEW" : "INTERRUPTED", unresolved ? "UNKNOWN_ATTEMPT" : "RESOLVED");
    }

    private static String tag(Job job) {
        return "\"job-v" + job.version() + "\"";
    }

    private ResponseEntity<ObjectNode> reply(Job job, boolean submitted) {
        return ResponseEntity.status(submitted ? 202 : 200).location(URI.create("/api/v1/jobs/" + job.id()))
                .eTag(tag(job)).body(view(job));
    }

    private ObjectNode view(Job job) {
        return store.mapper.createObjectNode().put("job_id", job.id().toString()).put("version", job.version())
                .put("status", job.status()).put("completed", job.completed()).put("total", job.total())
                .put("reason_code", job.reason());
    }
}
