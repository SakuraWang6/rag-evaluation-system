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
import java.util.UUID;
import java.util.function.Function;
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
    private final TrustedIdentity identity;
    private final JobReview review;
    private final TerminalStops stops;

    JobsController(JobStore store, JobAdmission admission, TrustedIdentity identity,
                   JobReview review, TerminalStops stops) {
        this.review = review;
        this.stops = stops;
        this.store = store;
        this.jdbc = store.jdbc;
        this.admission = admission;
        this.identity = identity;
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

    @GetMapping("/{id}/review")
    ResponseEntity<ObjectNode> review(HttpServletRequest request, @PathVariable UUID id) {
        return authenticated(request, id, "review", actor -> {
            Job job = store.lock(id);
            review.authorize(job, actor);
            var result = review.view(job);
            store.audit(actor.id(), id, "review", "ALLOW", null, null, null);
            return ResponseEntity.ok().eTag(tag(job)).body(result);
        });
    }

    @PostMapping("/{id}/{action:cancel|resume|resolve|publication|retry-stop}")
    ResponseEntity<ObjectNode> change(HttpServletRequest request, @PathVariable UUID id,
                                      @PathVariable String action, @RequestBody JsonNode body) {
        return write(request, id, action, body);
    }

    private <T> T authenticated(HttpServletRequest request, UUID id, String operation, Function<Actor, T> work) {
        var subject = identity.read(request);
        String role = subject.role();
        return store.transaction(subject.id(), id, operation, () -> {
            require(subject.authenticated(), 401, "UNAUTHENTICATED");
            require("researcher".equals(role) || "approver".equals(role), 403, "JOB_FORBIDDEN");
            return work.apply(new Actor(subject.id(), "approver".equals(role)));
        });
    }

    private ResponseEntity<ObjectNode> write(HttpServletRequest request, UUID id, String action, JsonNode body) {
        return authenticated(request, id, action, actor -> {
            boolean submit = id == null;
            boolean resolve = action.equals("resolve");
            boolean publication = action.equals("publication");
            require(!(publication || resolve) || actor.approver(), 403, "APPROVER_REQUIRED");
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
                job = lockForWrite(UUID.fromString((String) prior.get("result_ref")), actor, action);
                if (action.equals("retry-stop")) {
                    requireMatchingVersion(request, job);
                }
                if (publication || resolve) {
                    review.authorize(job, actor);
                }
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
                job = lockForWrite(id, actor, action);
                requireMatchingVersion(request, job);
                if (publication || resolve) {
                    review.authorize(job, actor);
                }
                int fields = switch (action) {
                    case "resolve" -> 4;
                    case "retry-stop" -> 2;
                    default -> 1;
                };
                require(publication || body.size() == fields, 422, "INVALID_REQUEST");
                field(body, "reason");
                switch (action) {
                    case "cancel" -> {
                        require(!JobStore.TERMINAL.contains(job.status()) && !store.publicationStarted(job)
                                && !store.cancelled(job), 409, "CANNOT_CANCEL");
                        store.stop(job, "CANCELLED", "OPERATOR_CANCELLED");
                    }
                    case "resume" -> {
                        require(job.status().equals("INTERRUPTED") && !store.cancelled(job), 409, "CANNOT_RESUME");
                        store.resetHandoff(job);
                        store.stop(job, "QUEUED", "RESUME_REQUESTED");
                    }
                    case "retry-stop" -> {
                        var version = body.path("stop_review_version");
                        require(version.isIntegralNumber() && version.canConvertToLong(), 422, "INVALID_REQUEST");
                        stops.retry(job, version.longValue());
                    }
                    case "resolve" -> review.resolve(job, body);
                    case "publication" -> review.publication(job, body);
                    default -> throw new GatewayException(404, "UNSUPPORTED_ROUTE");
                }
                job = store.lock(id);
            }
            String auditAction = publication ? "PUBLICATION_" + field(body, "disposition")
                    : resolve ? field(body, "disposition") : action;
            store.audit(actor.id(), job.id(), auditAction, "ALLOW",
                    submit ? null : field(body, "reason"), resolve ? uuid(body, "attempt_id") : null,
                    resolve ? digest(body, "evidence_digest") : body.path("artifact_digest").textValue());
            return reply(job, submit);
        });
    }

    private Job lockForWrite(UUID id, Actor actor, String action) {
        Job job = store.lock(id);
        actor.authorize(job.owner(), job.grantId());
        if (action.equals("retry-stop")) {
            // An execution grant can lapse while the engine still owes a stop acknowledgement.
            require(job.failedOrCancelled(), 409, "STOP_REVIEW_REQUIRED");
        } else {
            store.checkGrant(job);
        }
        return job;
    }

    private static void requireMatchingVersion(HttpServletRequest request, Job job) {
        String etag = request.getHeader("If-Match");
        require(etag != null, 428, "PRECONDITION_REQUIRED");
        require(etag.equals(tag(job)), 412, "PRECONDITION_FAILED");
    }

    private static String tag(Job job) {
        return "\"job-v" + job.version() + "\"";
    }

    private ResponseEntity<ObjectNode> reply(Job job, boolean submitted) {
        var result = view(job);
        stops.reviewVersion(job).ifPresent(version -> result.put("stop_review_version", version));
        return ResponseEntity.status(submitted ? 202 : 200).location(URI.create("/api/v1/jobs/" + job.id()))
                .eTag(tag(job)).body(result);
    }

    private ObjectNode view(Job job) {
        return store.mapper.createObjectNode().put("job_id", job.id().toString()).put("run_id", job.runId())
                .put("version", job.version())
                .put("status", job.status()).put("completed", job.completed()).put("total", job.total())
                .put("reason_code", job.reason());
    }
}
