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
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

@Component
@Transactional(propagation = Propagation.MANDATORY)
class Disclosures {
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final StudyReports reports;

    Disclosures(JobStore store, StudyReports reports) {
        this.store = store;
        this.jdbc = store.jdbc;
        this.reports = reports;
    }

    ObjectNode approve(UUID id, String actor, JsonNode body, boolean replay) {
        UUID registration = uuid(body, "registration_id");
        String recipient = field(body, "subject_id");
        String version = digest(body, "report_digest");
        String reason = field(body, "reason");
        require(body.size() == 5 && recipient.length() <= 256 && recipient.equals(recipient.strip()),
                422, "INVALID_REQUEST");
        require(!actor.equals(recipient), 403, "SELF_APPROVAL");
        reports.verified(registration);
        var owners = jdbc.queryForList("""
                SELECT registered_by FROM experiment_registrations JOIN study_reports USING(registration_id)
                WHERE registration_id=? AND report_digest=?
                """, String.class, registration, version);
        require(owners.size() == 1, 409, "REPORT_VERSION_MISMATCH");
        require(!actor.equals(owners.getFirst()), 403, "SELF_APPROVAL");
        if (!replay) {
            OffsetDateTime expires;
            try {
                expires = OffsetDateTime.parse(field(body, "expires_at"));
            } catch (DateTimeParseException invalid) {
                throw new GatewayException(422, "INVALID_EXPIRY");
            }
            require(expires.getYear() <= 9999 && expires.getOffset().equals(ZoneOffset.UTC)
                    && expires.isAfter(jdbc.queryForObject("SELECT clock_timestamp()", OffsetDateTime.class)),
                    422, "INVALID_EXPIRY");
            jdbc.update("""
                    INSERT INTO disclosures(disclosure_id,registration_id,subject_id,report_digest,approved_by,reason,expires_at)
                    VALUES (?,?,?,?,?,?,?)
                    """, id, registration, recipient, version, actor, reason, expires);
        }
        var result = status(id);
        require(result.required("active").asBoolean(), 403, "DISCLOSURE_FORBIDDEN");
        return result;
    }

    ObjectNode status(UUID id) {
        var result = jdbc.query("""
                SELECT d.registration_id,d.subject_id,d.report_digest,d.expires_at,x.revoked_at,
                       EXISTS(SELECT FROM active_disclosures WHERE disclosure_id=d.disclosure_id)
                FROM disclosures d LEFT JOIN disclosure_revocations x USING(disclosure_id) WHERE d.disclosure_id=?
                """, (rs, n) -> {
            var revoked = rs.getTimestamp(5);
            return store.mapper.createObjectNode().put("disclosure_id", id.toString())
                    .put("registration_id",rs.getString(1)).put("subject_id",rs.getString(2))
                    .put("report_digest",rs.getString(3)).put("expires_at",rs.getTimestamp(4).toInstant().toString())
                    .put("revoked_at",revoked == null ? null : revoked.toInstant().toString()).put("active", rs.getBoolean(6));
        }, id);
        require(result.size()==1, 404, "DISCLOSURE_NOT_FOUND");
        return result.getFirst();
    }

    ObjectNode revoke(UUID id, String actor, JsonNode body, boolean replay) {
        require(body.size()==1, 422, "INVALID_REQUEST");
        var rows = jdbc.queryForList("""
                SELECT d.subject_id,r.registered_by FROM disclosures d JOIN experiment_registrations r USING(registration_id)
                WHERE d.disclosure_id=? FOR UPDATE OF d
                """,id);
        require(!rows.isEmpty(), 404, "DISCLOSURE_NOT_FOUND");
        var parties = rows.getFirst();
        require(!actor.equals(parties.get("subject_id")) && !actor.equals(parties.get("registered_by")),
                403, "SELF_APPROVAL");
        if (!replay) {
            require(jdbc.update("""
                    INSERT INTO disclosure_revocations(disclosure_id,revoked_by,reason) VALUES (?,?,?)
                    ON CONFLICT DO NOTHING
                    """,id,actor,field(body,"reason"))==1, 409, "REVOCATION_CONFLICT");
        }
        return status(id);
    }

    ObjectNode list(UUID study, String actor) {
        ObjectNode result = store.mapper.createObjectNode();
        var items = result.putArray("items");
        jdbc.query("""
                SELECT disclosure_id,report_digest,expires_at FROM active_disclosures
                WHERE study_id=? AND subject_id=? ORDER BY approved_at,disclosure_id
                """,rs -> {
            items.addObject().put("disclosure_id",rs.getString(1)).put("report_digest",rs.getString(2))
                    .put("expires_at",rs.getTimestamp(3).toInstant().toString()).put("scope","DISCLOSED");
        },study,actor);
        return result;
    }

    ObjectNode scope(UUID id, String subject, String version, UUID study, String run, String caseId, int repetition) {
        require(version != null && version.matches("sha256:[0-9a-f]{64}"),422,"REPORT_DIGEST_REQUIRED");
        var records = jdbc.query("""
                SELECT study_id,registration_id FROM active_disclosures
                WHERE disclosure_id=? AND subject_id=? AND report_digest=?
                """, (rs,i) -> store.mapper.createObjectNode().put("study_id",rs.getString(1))
                .put("registration_id",rs.getString(2)).put("subject_id",subject)
                .put("disclosure_id",id.toString()).put("report_digest",version),id,subject,version);
        require(records.size()==1,403,"DISCLOSURE_FORBIDDEN");
        var grant = records.getFirst();
        if (run == null) {
            require(study != null && study.equals(uuid(grant,"study_id")),403,"DISCLOSURE_FORBIDDEN");
        } else {
            require(repetition>0,422,"REPETITION_REQUIRED");
            require(jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM eval_jobs j JOIN eval_runs r USING(job_id)
                    JOIN eval_case_checkpoints c USING(run_pk) WHERE j.registration_id=? AND r.run_id=?
                    AND c.case_id=? AND c.repetition=? AND c.status='VERIFIED')
                    """,Boolean.class,uuid(grant,"registration_id"),run,caseId,repetition),403,"DISCLOSURE_FORBIDDEN");
            grant.put("run_id",run).put("case_id",caseId).put("repetition",repetition);
        }
        return grant;
    }

    void lockActive(UUID id) {
        // Lock first, then take a fresh snapshot in case revocation committed while we waited.
        require(!jdbc.queryForList("SELECT disclosure_id FROM disclosures WHERE disclosure_id=? FOR SHARE", id).isEmpty(),
                403,"DISCLOSURE_FORBIDDEN");
        var registrations = jdbc.queryForList("SELECT registration_id FROM active_disclosures WHERE disclosure_id=?",
                UUID.class,id);
        require(!registrations.isEmpty(),403,"DISCLOSURE_FORBIDDEN");
        reports.verified(registrations.getFirst());
    }
}
