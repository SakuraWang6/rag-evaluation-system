package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.time.format.DateTimeParseException;
import java.time.temporal.ChronoUnit;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** The caller commits the decision, idempotency record and audit together. */
@Component
@Transactional(propagation = Propagation.MANDATORY)
class GrantService {
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final ExceptionService exceptions;

    private final StudyManifest manifests;

    GrantService(JobStore store, ExceptionService exceptions, StudyManifest manifests) {
        this.manifests = manifests;
        this.store = store;
        this.jdbc = store.jdbc;
        this.exceptions = exceptions;
    }

    ObjectNode requestException(UUID registrationId, String actor, JsonNode body, boolean replay) {
        return exceptions.request(registrationId, actor, body, replay);
    }

    record Registration(UUID id, UUID study, String owner, String digest) {}

    interface ApprovalRequest {
        Registration verify();
    }

    private Registration binding(UUID id, String actor, String expected, List<Map<String, Object>> rows) {
        require(!rows.isEmpty(), 404, "REGISTRATION_NOT_FOUND");
        var row = rows.getFirst();
        String owner = (String) row.get("registered_by");
        require(!actor.equals(owner), 403, "SELF_APPROVAL");
        require(expected.equals(row.get("registration_digest")), 409, "REGISTRATION_DRIFT");
        return new Registration(id, (UUID) row.get("study_id"), owner, expected);
    }

    /** Read the immutable registration, then release the connection before checking the live plans. */
    @Transactional(readOnly = true)
    ApprovalRequest prepare(String actor, JsonNode body) {
        UUID id = uuid(body, "registration_id");
        require(body.size() == (body.has("exception_digest") ? 5 : 4), 422, "INVALID_REQUEST");
        field(body, "reason");
        String expected = digest(body, "registration_digest");
        var rows = jdbc.queryForList("""
                SELECT study_id, registered_by, registration_digest, manifest,
                       EXISTS(SELECT FROM registration_decisions WHERE registration_id = r.registration_id) AS decided
                FROM experiment_registrations r WHERE registration_id = ?
                """, id);
        var registration = binding(id, actor, expected, rows);
        if ((boolean) rows.getFirst().get("decided")) {
            // A concurrent replica may have committed this key. Let the final transaction resolve the replay.
            return () -> null;
        }
        expiry(field(body, "expires_at"));
        String frozen = rows.getFirst().get("manifest").toString();
        return () -> {
            JsonNode manifest = store.json(frozen);
            require(StudyManifest.fingerprint(manifest).equals(expected), 409, "REGISTRATION_DRIFT");
            manifests.revalidate(manifest);
            return registration;
        };
    }

    ObjectNode approve(UUID id, String actor, JsonNode body, boolean replay, Registration checked) {
        require(id.equals(uuid(body, "registration_id")), 422, "INVALID_REQUEST");
        return decide(id, actor, body, true, replay, checked);
    }

    ObjectNode reject(UUID id, String actor, JsonNode body, boolean replay) {
        require(body.size() == 2, 422, "INVALID_REQUEST");
        return decide(id, actor, body, false, replay, null);
    }

    private ObjectNode decide(UUID registrationId, String actor, JsonNode body, boolean approve, boolean replay,
                              Registration checked) {
        String expected = digest(body, "registration_digest");
        String reason = field(body, "reason");
        String decision = approve ? "APPROVED" : "REJECTED";
        var registrations = jdbc.queryForList("""
                SELECT study_id, registered_by, registration_digest FROM experiment_registrations
                WHERE registration_id = ? FOR UPDATE
                """, registrationId);
        var registration = binding(registrationId, actor, expected, registrations);

        // Use a fresh statement after acquiring the lock to see a racing decision's commit.
        var prior = jdbc.queryForList("""
                SELECT decision, decided_by FROM registration_decisions WHERE registration_id = ?
                """, registrationId);
        if (replay) {
            require(!prior.isEmpty() && decision.equals(prior.getFirst().get("decision"))
                    && actor.equals(prior.getFirst().get("decided_by")), 409, "DECISION_CONFLICT");
            return result(registrationId, decision);
        }
        require(prior.isEmpty(), 409, "DECISION_CONFLICT");
        require(!approve || registration.equals(checked), 409, "REGISTRATION_DRIFT");
        int suites = jdbc.queryForObject("SELECT count(*) FROM registration_suites WHERE registration_id = ?",
                Integer.class, registrationId);
        require(suites > 0, 409, "INVALID_SEALED_REGISTRATION");
        var pools = approve ? lockPools(registrationId) : List.<Pool>of();
        require(!approve || pools.size() == suites, 409, "INVALID_SEALED_REGISTRATION");

        jdbc.update("""
                INSERT INTO registration_decisions (registration_id, decision, decided_by, reason, registration_digest)
                VALUES (?, ?, ?, ?, ?)
                """, registrationId, decision, actor, reason, expected);
        if (approve) {
            OffsetDateTime expires = expiry(field(body, "expires_at"));
            boolean exception = exceptions.approveIfRequested(registrationId, actor, body);
            for (Pool pool : pools) {
                allocate(registrationId, registration.study(), pool, expires, exception);
            }
        }
        return result(registrationId, decision);
    }

    private record Pool(UUID id, UUID suite, int batches, int arms) {}

    private List<Pool> lockPools(UUID registrationId) {
        // Always lock every domain in the same order. Count allocations only
        // after this statement, including grants that expired or were revoked.
        return jdbc.query("""
                SELECT p.pool_id, s.suite_id, p.batch_limit, p.arm_limit
                FROM registration_suites s JOIN holdout_pools p USING (pool_id)
                WHERE s.registration_id = ? ORDER BY p.pool_id FOR UPDATE OF p
                """, (rs, i) -> new Pool(rs.getObject(1, UUID.class), rs.getObject(2, UUID.class),
                rs.getInt(3), rs.getInt(4)), registrationId);
    }

    private OffsetDateTime expiry(String value) {
        try {
            OffsetDateTime expiry = OffsetDateTime.parse(value).truncatedTo(ChronoUnit.MICROS);
            require(expiry.getOffset().equals(ZoneOffset.UTC) && expiry.getYear() <= 9999
                    && expiry.isAfter(jdbc.queryForObject("SELECT clock_timestamp()", OffsetDateTime.class)),
                    422, "INVALID_EXPIRY");
            return expiry;
        } catch (DateTimeParseException invalid) {
            throw new GatewayException(422, "INVALID_EXPIRY");
        }
    }

    private record Arm(UUID id, String digest, int used) {}

    private void allocate(UUID registration, UUID study, Pool pool, OffsetDateTime expiry, boolean exception) {
        int batches = jdbc.queryForObject("""
                SELECT coalesce(max(batch_slot), 0) FROM sealed_test_grants WHERE pool_id = ?
                """, Integer.class, pool.id());
        require(batches < Integer.MAX_VALUE && (exception || batches < pool.batches()), 409, "QUOTA_EXHAUSTED");
        var arms = jdbc.query("""
                SELECT a.arm_id, a.config_digest, coalesce(max(g.arm_slot), 0)
                FROM study_arms a LEFT JOIN grant_arms g
                    ON g.pool_id = ? AND g.config_digest = a.config_digest
                WHERE a.study_id = ? GROUP BY a.arm_id, a.config_digest ORDER BY a.config_digest
                """, (rs, i) -> new Arm(rs.getObject(1, UUID.class), rs.getString(2), rs.getInt(3)), pool.id(), study);
        require(!arms.isEmpty(), 409, "INVALID_SEALED_REGISTRATION");
        require(arms.stream().allMatch(arm -> arm.used() < Integer.MAX_VALUE && (exception || arm.used() < pool.arms())),
                409, "QUOTA_EXHAUSTED");
        UUID grant = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO job_grants (grant_id, registration_id, suite_id, expires_at) VALUES (?, ?, ?, ?)
                """, grant, registration, pool.suite(), expiry);
        jdbc.update("""
                INSERT INTO sealed_test_grants (grant_id, registration_id, suite_id, pool_id, batch_slot)
                VALUES (?, ?, ?, ?, ?)
                """, grant, registration, pool.suite(), pool.id(), batches + 1);
        for (Arm arm : arms) {
            jdbc.update("""
                    INSERT INTO grant_arms (grant_id, arm_id, pool_id, config_digest, arm_slot)
                    VALUES (?, ?, ?, ?, ?)
                    """, grant, arm.id(), pool.id(), arm.digest(), arm.used() + 1);
        }
    }

    private ObjectNode result(UUID registrationId, String decision) {
        var reply = store.mapper.createObjectNode().put("registration_id", registrationId.toString())
                .put("decision", decision)
                .put("classification", jdbc.queryForObject("SELECT study_classification(?)", String.class, registrationId));
        var ids = reply.putArray("grant_ids");
        jdbc.queryForList("""
                SELECT grant_id FROM sealed_test_grants WHERE registration_id = ? ORDER BY pool_id
                """, UUID.class, registrationId).forEach(id -> ids.add(id.toString()));
        return reply;
    }

    ObjectNode status(UUID id) {
        var matches = jdbc.query("""
                SELECT j.registration_id,j.expires_at,j.revoked_at,study_classification(j.registration_id),
                       NOT EXISTS (SELECT FROM job_grants g WHERE g.registration_id=j.registration_id
                         AND (g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp())) AS batch_active,
                       j.suite_id
                FROM job_grants j
                JOIN sealed_test_grants s USING(grant_id) WHERE j.grant_id=?
                """, (rs, n) -> {
            var revoked = rs.getObject(3, OffsetDateTime.class);
            return store.mapper.createObjectNode().put("grant_id", id.toString())
                    .put("registration_id", rs.getString(1))
                    .put("classification", rs.getString(4)).put("batch_active", rs.getBoolean(5))
                    .put("suite_id", rs.getString(6))
                    .put("expires_at", rs.getObject(2, OffsetDateTime.class).toInstant().toString())
                    .put("revoked_at", revoked == null ? null : revoked.toInstant().toString());
        }, id);
        require(!matches.isEmpty(), 404, "GRANT_NOT_FOUND");
        return matches.getFirst();
    }

    ObjectNode revocation(UUID id, String actor) {
        var rows = jdbc.query("""
                SELECT g.registration_id,g.suite_id,g.revoked_at,v.revoked_by,v.reason,r.study_id
                FROM job_grants g JOIN execution_revocations v USING(grant_id,revoked_at)
                JOIN experiment_registrations r USING(registration_id)
                WHERE g.grant_id=? AND r.registered_by<>?
                """, (rs, n) -> store.mapper.createObjectNode()
                .put("grant_id", id.toString()).put("registration_id", rs.getString(1))
                .put("suite_id", rs.getString(2)).put("scope", "REGISTRATION")
                .put("revoked_at", rs.getObject(3, OffsetDateTime.class).toInstant().toString())
                .put("revoked_by", rs.getString(4)).put("reason", rs.getString(5))
                .put("study_id", rs.getString(6)), id, actor);
        require(rows.size() == 1, 404, "REVOCATION_NOT_FOUND");
        return rows.getFirst();
    }

    ObjectNode revoke(UUID grantId, String actor, JsonNode body, boolean replay) {
        require(body.size() == 1, 422, "INVALID_REQUEST");
        String reason = field(body, "reason");
        var grants = jdbc.query("""
                SELECT j.revoked_at, r.registered_by FROM job_grants j
                JOIN sealed_test_grants s USING (grant_id, registration_id, suite_id)
                JOIN experiment_registrations r USING (registration_id)
                WHERE j.grant_id = ? FOR UPDATE OF j
                """, (rs, i) -> new Revocation(rs.getObject(1, OffsetDateTime.class), rs.getString(2)), grantId);
        require(!grants.isEmpty(), 404, "GRANT_NOT_FOUND");
        var grant = grants.getFirst();
        require(!actor.equals(grant.owner()), 403, "SELF_APPROVAL");
        require((grant.at() != null) == replay, 409, "REVOCATION_CONFLICT");
        // #9 checks all grants in a registration under a shared lock. Revoking
        // one blocks the entire batch without releasing any pool slots.
        OffsetDateTime at = replay ? grant.at() : jdbc.queryForObject("""
                UPDATE job_grants SET revoked_at = clock_timestamp() WHERE grant_id = ? RETURNING revoked_at
                """, OffsetDateTime.class, grantId);
        if (!replay) {
            jdbc.update("""
                    INSERT INTO execution_revocations(grant_id, revoked_by, revoked_at, reason) VALUES (?,?,?,?)
                    """, grantId, actor, at, reason);
        }
        return store.mapper.createObjectNode().put("grant_id", grantId.toString())
                .put("revoked_at", at.toInstant().toString()).put("scope", "REGISTRATION");
    }

    private record Revocation(OffsetDateTime at, String owner) {}
}
