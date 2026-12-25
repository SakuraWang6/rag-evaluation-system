package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;
import static java.nio.charset.StandardCharsets.UTF_8;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.RequestDigest;
import io.rageval.controlplane.gateway.CanonicalJson;
import jakarta.servlet.http.HttpServletRequest;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.util.Objects;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.Function;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.slf4j.MDC;
import org.springframework.dao.DataAccessException;
import org.springframework.stereotype.Component;
import org.springframework.transaction.TransactionException;
import org.springframework.transaction.support.TransactionTemplate;

/** Commit the resource, idempotency key and allow event together. Record denials after rollback. */
@Component
class GovernanceRequests {
    private static final Logger LOG = LoggerFactory.getLogger(GovernanceRequests.class);
    private final TrustedIdentity identity;
    private final JobStore store;
    private final TransactionTemplate transactions;
    private record Key(String actor, String operation, String digest) {}
    private final ConcurrentHashMap<Key, CompletableFuture<Void>> preparing = new ConcurrentHashMap<>();

    GovernanceRequests(TrustedIdentity identity, JobStore store, TransactionTemplate transactions) {
        this.identity = identity;
        this.store = store;
        this.transactions = transactions;
    }

    interface Operation {
        ObjectNode apply(String actor, UUID resource, boolean replay);
    }

    interface PreparedOperation<T> {
        ObjectNode apply(String actor, UUID resource, boolean replay, T prepared);
    }

    ObjectNode run(HttpServletRequest request, String role, String operation, UUID target, JsonNode body,
                   Operation work) {
        return runPrepared(request, role, operation, target, body, null,
                (actor, id, replay, unused) -> work.apply(actor, id, replay));
    }

    /** Run slow preparation outside the transaction. Only the final transaction may publish a result. */
    <T> ObjectNode runPrepared(HttpServletRequest request, String role, String operation, UUID target, JsonNode body,
                               Function<String, T> prepare, PreparedOperation<T> work) {
        var actor = identity.read(request);
        String hash = RequestDigest.sha256(request.getMethod() + " " + request.getRequestURI(),
                body == null ? new byte[0] : CanonicalJson.bytes(body));
        // A failed registration has no assigned registration ID. Attribute the attempt to the previewed study.
        String parent = "registration.freeze".equals(operation) ? "study_id" : "registration_id";
        UUID reference = target == null && body != null ? resourceReference(body, parent) : target;
        Key pending = null;
        var done = prepare == null ? null : new CompletableFuture<Void>();
        try {
            require(actor.authenticated(), 401, "UNAUTHENTICATED");
            require(actor.role().equals(role), 403, "ROLE_FORBIDDEN");
            String keyDigest = body == null ? null : idempotencyKey(request, body);
            // Queue same-key retries locally without tying up pool connections. The
            // unique insert below still decides races across control-plane replicas.
            if (prepare != null) {
                pending = new Key(actor.id(), operation, keyDigest);
                var prior = preparing.put(pending, done);
                if (prior != null) {
                    prior.join();
                }
            }
            T prepared = prepare == null || committed(pending) ? null : prepare.apply(actor.id());
            return transactions.execute(tx -> {
                UUID id = target;
                boolean replay = false;
                if (body != null) {
                    if (id == null) {
                        id = UUID.randomUUID();
                    }
                    replay = store.jdbc.update("""
                            INSERT INTO idempotency_records(principal_id,operation,key_digest,request_digest,result_ref)
                            VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING
                            """, actor.id(), operation, keyDigest, hash, id.toString()) == 0;
                    if (replay) {
                        var prior = store.jdbc.queryForMap("""
                                SELECT request_digest, result_ref FROM idempotency_records
                                WHERE principal_id=? AND operation=? AND key_digest=?
                                """, actor.id(), operation, keyDigest);
                        require(hash.equals(prior.get("request_digest")), 409, "IDEMPOTENCY_CONFLICT");
                        id = UUID.fromString(prior.get("result_ref").toString());
                    }
                }
                var result = work.apply(actor.id(), id, replay, prepared);
                if ("report.freeze".equals(operation) && !replay && !id.equals(Job.uuid(result, "report_id"))) {
                    UUID original = Job.uuid(result, "report_id");
                    store.jdbc.update("""
                            UPDATE idempotency_records SET result_ref=? WHERE principal_id=? AND operation=?
                            AND result_ref=? AND request_digest=?
                            """, original.toString(), actor.id(), operation, id.toString(), hash);
                    id = original;
                }
                String pin = result.path("report_digest").asText(result.path("exception_digest")
                        .asText(result.path("registration_digest").asText(hash)));
                if (operation.startsWith("diagnosis.")) {
                    // Bind the bounded selection or answer without logging its coordinates.
                    pin = StudyManifest.fingerprint(result);
                } else if ("case.read".equals(operation)) {
                    // A reviewer can match a disclosed coordinate to its digest
                    // without putting case identifiers or restricted text in the log.
                    var coordinate = store.mapper.createObjectNode();
                    for (String key : java.util.List.of("report_digest", "run_id", "case_id", "repetition")) {
                        coordinate.set(key, result.required(key));
                    }
                    pin = StudyManifest.fingerprint(coordinate);
                }
                audit(actor.id(), operation, id, "ALLOW", replay ? "REPLAY" : "OK", pin);
                return result;
            });
        } catch (GatewayException denied) {
            deny(actor.id(), operation, reference, denied.code(), hash);
            throw denied;
        } catch (DataAccessException | TransactionException failed) {
            deny(actor.id(), operation, reference, "POLICY_STORE_ERROR", hash);
            throw failed;
        } finally {
            if (pending != null) {
                done.complete(null);
                preparing.remove(pending, done);
            }
        }
    }

    static UUID resourceReference(JsonNode body, String field) {
        // Preserve attribution for well-formed denials. Validate malformed IDs inside the audited boundary.
        String value = body.path(field).asText();
        try {
            UUID id = UUID.fromString(value);
            return id.toString().equalsIgnoreCase(value) ? id : null;
        } catch (IllegalArgumentException invalid) {
            return null;
        }
    }

    private boolean committed(Key key) {
        return store.jdbc.queryForObject("""
                SELECT EXISTS(SELECT FROM idempotency_records
                    WHERE principal_id=? AND operation=? AND key_digest=?)
                """, Boolean.class, key.actor(), key.operation(), key.digest());
    }

    private String idempotencyKey(HttpServletRequest request, JsonNode body) {
        require(body.isObject(), 422, "INVALID_REQUEST");
        String key = request.getHeader("Idempotency-Key");
        require(key != null && !key.isBlank() && key.length() <= 256, 400, "IDEMPOTENCY_KEY_REQUIRED");
        return ServiceTokens.digest(key.getBytes(UTF_8));
    }

    ObjectNode history(UUID registration, HttpServletRequest request) {
        long after;
        OffsetDateTime start;
        OffsetDateTime end;
        try {
            after = Long.parseLong(Objects.requireNonNullElse(request.getParameter("after"), "0"));
            start = OffsetDateTime.parse(Objects.requireNonNullElse(request.getParameter("from"), "0001-01-01T00:00:00Z"));
            end = OffsetDateTime.parse(Objects.requireNonNullElse(request.getParameter("to"), "9999-12-31T23:59:59Z"));
        } catch (NumberFormatException | DateTimeParseException invalid) {
            throw new GatewayException(422, "INVALID_AUDIT_FILTER");
        }
        require(after >= 0 && end.isAfter(start), 422, "INVALID_AUDIT_FILTER");
        var result = store.mapper.createObjectNode();
        var items = result.putArray("items");
        store.jdbc.query("""
                SELECT audit_id,actor_id,action,resource_id,decision,reason_code,occurred_at,facts_digest
                FROM audit_logs WHERE registration_id=? AND audit_id>? AND occurred_at>=? AND occurred_at<?
                AND action=coalesce(?,action) ORDER BY audit_id LIMIT 200
                """, rs -> {
            items.addObject().put("audit_id", rs.getLong(1)).put("actor_id", rs.getString(2))
                    .put("action", rs.getString(3)).put("resource_id", rs.getString(4))
                    .put("decision", rs.getString(5)).put("reason_code", rs.getString(6))
                    .put("occurred_at", rs.getTimestamp(7).toInstant().toString()).put("facts_digest", rs.getString(8));
            result.put("cursor", rs.getLong(1));
        }, registration, after, start, end, request.getParameter("action"));
        return result;
    }

    void deny(String actor, String operation, UUID id, String reason, String hash) {
        try {
            transactions.executeWithoutResult(tx -> audit(actor, operation, id, "DENY", reason, hash));
        } catch (DataAccessException | TransactionException unavailable) {
            // The policy store itself can fail. Keep a correlation signal without SQL, parameters or payloads.
            LOG.error("GOVERNANCE_AUDIT_WRITE_FAILED action={} trace_id={} reason={}",
                    operation, MDC.get("trace_id"), reason);
            throw unavailable;
        }
    }

    void audit(String actor, String action, UUID target, String verdict, String reason, String hash) {
        store.jdbc.update("""
                INSERT INTO audit_logs(registration_id,actor_id,action,resource_id,decision,reason_code,request_id,facts_digest)
                VALUES (coalesce(
                    (SELECT registration_id FROM experiment_registrations WHERE registration_id=? OR study_id=? LIMIT 1),
                    (SELECT registration_id FROM sealed_test_grants WHERE grant_id=?),
                    (SELECT registration_id FROM study_reports WHERE report_id=?),
                    (SELECT registration_id FROM disclosures WHERE disclosure_id=?)),?,?,?,?,?,?,?)
                """, target, target, target, target, target, actor, action, target, verdict, reason,
                MDC.get("trace_id"), hash);
    }
}
