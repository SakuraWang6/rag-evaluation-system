package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.gateway.CanonicalJson;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** Only an immutable version reference crosses the control plane before disclosure. */
@Component
@Transactional(propagation = Propagation.MANDATORY)
class StudyReports {
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final PythonClient python;

    StudyReports(JobStore store, PythonClient python) {
        this.store = store;
        this.jdbc = store.jdbc;
        this.python = python;
    }

    void verified(UUID registration) {
        var grants = jdbc.queryForList("SELECT grant_id FROM sealed_test_grants WHERE registration_id=?",
                UUID.class, registration);
        require(!grants.isEmpty() && store.authorized(registration, grants.getFirst()), 403, "GRANT_REVOKED");
        require(jdbc.queryForObject("SELECT EXISTS(SELECT FROM verified_studies WHERE registration_id=?)",
                Boolean.class, registration), 409, "BATCH_INCOMPLETE");
    }

    ObjectNode freeze(UUID id, String actor, JsonNode body, boolean replay) {
        UUID registration = uuid(body, "registration_id");
        String pin = digest(body, "registration_digest");
        require(body.size() == 2, 422, "INVALID_REQUEST");
        verified(registration);
        var row = jdbc.queryForMap("""
                SELECT study_id,registration_digest,manifest,study_classification(registration_id) AS classification
                FROM experiment_registrations WHERE registration_id=? FOR UPDATE
                """, registration);
        JsonNode manifest = store.json(row.get("manifest").toString());
        require(pin.equals(row.get("registration_digest")) && pin.equals(StudyManifest.fingerprint(manifest)),
                409, "REGISTRATION_DRIFT");
        if (replay) {
            return summary(id);
        }
        String classification = row.get("classification").toString();
        if (!fullyMetered(registration)) {
            classification = "EXPLORATORY";
        }
        var request = store.mapper.createObjectNode().put("registration_id", registration.toString())
                .put("registration_digest", pin).put("study_id", row.get("study_id").toString())
                .put("classification", classification);
        request.set("analysis", manifest.required("analysis"));
        var runs = request.putArray("runs");
        jdbc.query("""
                SELECT r.run_id,r.artifact_digest,j.plan_digest,s.domain,a.arm_code,j.member_id,j.experiment_id
                FROM eval_jobs j JOIN eval_runs r USING (job_id) JOIN benchmark_suites s USING (suite_id)
                JOIN study_arms a USING (study_id,arm_id) WHERE j.registration_id=?
                ORDER BY s.domain,j.member_id,a.arm_code
                """, rs -> {
            runs.addObject().put("run_id", rs.getString(1)).put("artifact_digest", rs.getString(2))
                    .put("plan_digest", rs.getString(3)).put("domain", rs.getString(4))
                    .put("arm_code", rs.getString(5)).put("member_id", rs.getString(6))
                    .put("experiment_id", rs.getString(7));
        }, registration);
        require(runs.size() == manifest.required("plans").size(), 409, "BATCH_INCOMPLETE");
        var reply = python.report(true, CanonicalJson.bytes(request));
        String result = field(reply, "classification");
        require(reply.path("study_id").equals(request.get("study_id"))
                && reply.path("registration_id").equals(request.get("registration_id"))
                && (classification.equals(result) || result.equals("EXPLORATORY")), 409, "ARTIFACT_INVALID");
        String report = digest(reply, "report_digest");
        verified(registration);
        jdbc.update("""
                INSERT INTO study_reports (report_id,registration_id,report_digest,classification,frozen_by)
                VALUES (?,?,?,?,?) ON CONFLICT (registration_id,report_digest) DO NOTHING
                """, id, registration, report, result, actor);
        UUID frozen = jdbc.queryForObject("""
                SELECT report_id FROM study_reports WHERE registration_id=? AND report_digest=?
                """, UUID.class, registration, report);
        return summary(frozen);
    }

    private ObjectNode summary(UUID report) {
        var records = jdbc.query("""
                SELECT p.registration_id,p.report_digest,p.classification,r.study_id
                FROM study_reports p JOIN verified_studies r USING (registration_id) WHERE p.report_id=?
                """, (rs, i) -> store.mapper.createObjectNode().put("report_id", report.toString())
                .put("registration_id", rs.getString(1)).put("report_digest", rs.getString(2))
                .put("classification", rs.getString(3)).put("study_id", rs.getString(4)), report);
        require(records.size() == 1, 403, "REPORT_UNAVAILABLE");
        return records.getFirst();
    }

    ObjectNode versions(UUID registration) {
        verified(registration);
        var reply = store.mapper.createObjectNode();
        var items = reply.putArray("items");
        jdbc.query("""
                SELECT report_digest,classification,frozen_at FROM study_reports
                WHERE registration_id=? ORDER BY frozen_at
                """, rs -> {
            items.addObject().put("report_digest", rs.getString(1)).put("classification", rs.getString(2))
                    .put("frozen_at", rs.getTimestamp(3).toInstant().toString());
        }, registration);
        return reply;
    }

    private boolean fullyMetered(UUID registration) {
        return jdbc.queryForObject("""
                SELECT NOT EXISTS (
                    SELECT FROM eval_jobs j JOIN job_admissions a USING(admission_id) JOIN eval_runs r USING(job_id)
                    JOIN eval_case_checkpoints c USING(run_pk)
                    WHERE j.registration_id=? AND NOT EXISTS (
                        SELECT FROM llm_usage_ledger u WHERE u.job_id=j.job_id AND u.checkpoint_id=c.checkpoint_id
                          AND u.attempt_id=c.attempt_id AND u.phase='query' AND u.outcome='SUCCESS'
                          AND u.registration_id=j.registration_id AND u.finished_at IS NOT NULL
                          AND u.run_id=r.run_id AND u.case_id=c.case_id
                          AND u.provider||'/'||u.model||'@'||u.model_revision=(a.expected #>> '{research,generation_model}')
                          AND u.cache_hit=false AND u.input_tokens IS NOT NULL AND u.output_tokens IS NOT NULL
                          AND jsonb_exists(j.execution_policy->'allowed_models',u.provider||'/'||u.model||'@'||u.model_revision)
                    )
                ) AND NOT EXISTS (
                    SELECT FROM llm_usage_ledger WHERE registration_id=? AND
                      (cache_hit OR finished_at IS NULL OR outcome IN ('UNMETERED_EXTERNAL','INDETERMINATE'))
                )
                """, Boolean.class, registration, registration);
    }
}
