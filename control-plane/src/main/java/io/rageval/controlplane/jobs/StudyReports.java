package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.gateway.CanonicalJson;
import java.util.List;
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
        requireComplete(registration);
    }

    private void requireComplete(UUID registration) {
        boolean complete = jdbc.queryForObject("SELECT EXISTS(SELECT FROM verified_studies WHERE registration_id=?)",
                Boolean.class, registration);
        if (!complete) {
            // Distinguish a concurrent revocation or expiry from an unfinished run.
            requireActiveGrants(registration);
        }
        require(complete, 409, "BATCH_INCOMPLETE");
    }

    private void requireActiveGrants(UUID registration) {
        require(jdbc.queryForObject("""
                SELECT EXISTS(SELECT FROM sealed_test_grants WHERE registration_id=?)
                   AND NOT EXISTS(SELECT FROM job_grants WHERE registration_id=?
                                  AND (revoked_at IS NOT NULL OR expires_at<=clock_timestamp()))
                """, Boolean.class, registration, registration), 403, "GRANT_REVOKED");
    }

    record Frozen(String requestDigest, String classification, ObjectNode reply) {}

    interface FreezeRequest {
        Frozen send();
    }

    /** Neither locks nor a pooled connection may span the engine's bootstrap and verification. */
    @Transactional(readOnly = true)
    FreezeRequest prepare(JsonNode body) {
        UUID registration = uuid(body, "registration_id");
        String pin = digest(body, "registration_digest");
        require(body.size() == 2, 422, "INVALID_REQUEST");
        requireComplete(registration);
        var batch = registration(registration, pin);
        byte[] payload = CanonicalJson.bytes(binding(registration, pin, batch));
        requireActiveGrants(registration);
        String classification = batch.classification();
        return () -> new Frozen(ServiceTokens.digest(payload), classification, python.report(true, payload));
    }

    private record Batch(String study, JsonNode manifest, String classification) {}

    private Batch registration(UUID registration, String pin) {
        var row = jdbc.queryForMap("""
                SELECT study_id,registration_digest,manifest,study_classification(registration_id) AS classification
                FROM experiment_registrations WHERE registration_id=?
                """, registration);
        JsonNode manifest = store.json(row.get("manifest").toString());
        require(pin.equals(row.get("registration_digest")) && pin.equals(StudyManifest.fingerprint(manifest)),
                409, "REGISTRATION_DRIFT");
        return new Batch(row.get("study_id").toString(), manifest, row.get("classification").toString());
    }

    private ObjectNode binding(UUID registration, String pin, Batch batch) {
        String classification = batch.classification();
        boolean metered = fullyMetered(registration);
        if (classification.equals("CONFIRMATORY") && !metered) {
            classification = "EXPLORATORY";
        }
        var request = store.mapper.createObjectNode().put("registration_id", registration.toString())
                .put("registration_digest", pin).put("study_id", batch.study())
                .put("classification", classification).put("metering_complete", metered);
        request.set("analysis", batch.manifest().required("analysis"));
        var runs = request.putArray("runs");
        jdbc.query("""
                WITH tokens AS (
                    SELECT job_id,run_id,SUM(input_tokens + COALESCE(output_tokens,0)) AS query_tokens
                    FROM llm_usage_ledger WHERE registration_id=? AND phase='query' AND outcome='SUCCESS' AND ?
                    GROUP BY job_id,run_id
                )
                SELECT r.run_id,r.artifact_digest,j.plan_digest,s.domain,a.arm_code,j.member_id,j.experiment_id,
                       a.config_digest,t.query_tokens
                FROM eval_jobs j JOIN eval_runs r USING (job_id) JOIN benchmark_suites s USING (suite_id)
                JOIN study_arms a USING (study_id,arm_id) LEFT JOIN tokens t USING(job_id,run_id)
                WHERE j.registration_id=?
                ORDER BY s.domain,j.member_id,a.arm_code
                """, rs -> {
            var run = runs.addObject().put("run_id", rs.getString(1)).put("artifact_digest", rs.getString(2))
                    .put("plan_digest", rs.getString(3)).put("domain", rs.getString(4))
                    .put("arm_code", rs.getString(5)).put("member_id", rs.getString(6))
                    .put("experiment_id", rs.getString(7)).put("config_digest", rs.getString(8));
            if (metered && rs.getObject(9) != null) {
                run.put("query_tokens", rs.getLong(9));
            }
        }, registration, metered, registration);
        require(runs.size() == batch.manifest().required("plans").size(), 409, "BATCH_INCOMPLETE");
        return request;
    }

    ObjectNode publish(UUID id, String actor, JsonNode body, boolean replay, Frozen frozen) {
        UUID registration = uuid(body, "registration_id");
        String pin = digest(body, "registration_digest");
        // Lock in the same order as study start. Read again after any concurrent revoke commits.
        jdbc.queryForObject("SELECT registration_id FROM experiment_registrations WHERE registration_id=? FOR UPDATE",
                UUID.class, registration);
        verified(registration);
        var batch = registration(registration, pin);
        if (replay) {
            return summary(id);
        }
        var request = binding(registration, pin, batch);
        require(frozen != null && batch.classification().equals(frozen.classification())
                && StudyManifest.fingerprint(request).equals(frozen.requestDigest()), 409, "REPORT_INPUT_DRIFT");
        var reply = frozen.reply();
        String result = field(reply, "classification");
        require(reply.path("study_id").equals(request.get("study_id"))
                && reply.path("registration_id").equals(request.get("registration_id"))
                && (request.required("classification").asText().equals(result) || result.equals("EXPLORATORY")),
                409, "ARTIFACT_INVALID");
        String report = digest(reply, "report_digest");
        // The grant locks prevent revocation, but cannot stop the clock during metering.
        requireActiveGrants(registration);
        jdbc.update("""
                INSERT INTO study_reports (report_id,registration_id,report_digest,classification,frozen_by)
                VALUES (?,?,?,?,?) ON CONFLICT (registration_id,report_digest) DO NOTHING
                """, id, registration, report, result, actor);
        UUID published = jdbc.queryForObject("""
                SELECT report_id FROM study_reports WHERE registration_id=? AND report_digest=?
                """, UUID.class, registration, report);
        return summary(published);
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

    boolean fullyMetered(UUID registration) {
        return meteringGaps(registration).isEmpty();
    }

    record Gap(UUID jobId, String phase, Integer repetition, Integer warmup, UUID attempt, String reason) {}

    /** Check every required coordinate and reject off-plan calls, including surplus ones.
     * A confirmed non-dispatch can be retried. Only distinct successful logical calls count. */
    List<Gap> meteringGaps(UUID registration) {
        return jdbc.query("""
                WITH profiles AS (
                    SELECT * FROM jsonb_to_recordset(?::jsonb) AS profile(
                        profile text,adapter text,mode text,"preparationChats" int,"queryChats" int,
                        embeds boolean,shared boolean)
                ), jobs AS (
                    SELECT j.job_id, r.run_pk, r.run_id, j.total, j.execution_policy->'allowed_models' AS allowed,
                           a.expected #>> '{research,generation_model}' AS chat,
                           a.expected #>> '{research,required_models,1}' AS embedding,
                           (a.expected->>'repetitions')::integer AS rounds,
                           (a.expected->>'warmup_queries')::integer AS warmups,
                           p.profile,p."preparationChats" AS prep_chats,p."queryChats" AS query_chats,p.embeds,
                           p.embeds AND (NOT p.shared OR
                               j.execution_policy #>> '{index_snapshot,source_job_id}'=j.job_id::text) AS builds
                    FROM eval_jobs j JOIN job_admissions a USING(admission_id) LEFT JOIN eval_runs r USING(job_id)
                    LEFT JOIN profiles p ON p.adapter=a.expected #>> '{research,adapter_id}'
                       AND p.mode=a.expected->>'query_mode'
                       AND p.profile=j.execution_policy->>'model_profile'
                    WHERE j.registration_id=?
                ), checkpoints AS (
                    -- Keep a null checkpoint for jobs with no verified attempts.
                    -- Aggregate these rows directly, without joining counts back to
                    -- a poorly estimated list of recently inserted jobs.
                    SELECT j.job_id,j.total,j.profile,j.builds,j.query_chats,j.embeds,c.repetition,c.attempt_id
                    FROM jobs j LEFT JOIN eval_case_checkpoints c
                      ON c.run_pk=j.run_pk AND c.status='VERIFIED'
                ), expected AS (
                    SELECT job_id,'query' AS phase,repetition,NULL::integer AS warmup_index,attempt_id,
                           query_chats AS chats,embeds
                    FROM checkpoints WHERE attempt_id IS NOT NULL
                    UNION ALL
                    SELECT job_id,'ingestion',n,NULL,NULL,prep_chats,embeds
                    FROM jobs CROSS JOIN LATERAL generate_series(1,rounds) n WHERE builds
                    UNION ALL
                    SELECT job_id,'warmup',n,w,NULL,prep_chats,embeds
                    FROM jobs CROSS JOIN LATERAL generate_series(1,rounds) n
                              CROSS JOIN LATERAL generate_series(1,warmups) w WHERE embeds
                ), calls AS (
                    SELECT u.*, j.run_pk, j.chat, j.embedding, j.prep_chats, j.builds,
                           j.embeds, j.rounds, j.warmups, j.allowed,
                           u.provider||'/'||u.model||'@'||u.model_revision AS binding
                    FROM llm_usage_ledger u LEFT JOIN jobs j USING(job_id,run_id)
                    WHERE u.registration_id=?
                ), covered AS (
                    SELECT job_id,phase,repetition,warmup_index,attempt_id,
                           count(DISTINCT call_id) FILTER (WHERE route='/v1/chat/completions') AS chat_calls,
                           bool_or(route='/v1/embeddings') AS embedded
                    FROM calls WHERE outcome='SUCCESS' AND phase<>'review'
                    GROUP BY job_id,phase,repetition,warmup_index,attempt_id
                ), gaps AS (
                    SELECT e.job_id,e.phase,e.repetition,e.warmup_index,e.attempt_id,m.reason
                    FROM expected e LEFT JOIN covered c ON c.job_id=e.job_id AND c.phase=e.phase
                       AND c.repetition=e.repetition
                       -- UUIDs and integer indexes never serialize to the empty string.
                       -- Use the entire nullable coordinate as a join key, even when
                       -- one repetition contains many thousands of queries.
                       AND coalesce(c.warmup_index::text,'')=coalesce(e.warmup_index::text,'')
                       AND coalesce(c.attempt_id::text,'')=coalesce(e.attempt_id::text,'')
                    CROSS JOIN LATERAL (VALUES ('MISSING_CHAT',coalesce(c.chat_calls,0)<e.chats),
                         ('MISSING_EMBEDDING',e.embeds AND c.embedded IS NOT TRUE)) m(reason,missing)
                    WHERE m.missing
                    UNION ALL
                    SELECT job_id,phase,repetition,warmup_index,attempt_id,'INVALID_CALL' FROM calls u
                    WHERE finished_at IS NULL OR cache_hit IS DISTINCT FROM false
                    OR outcome NOT IN ('SUCCESS','LOCAL_CONCURRENCY','LOCAL_THROTTLE','CONNECT_FAILED',
                        'UPSTREAM_429','UPSTREAM_502','UPSTREAM_503','UPSTREAM_REJECTED',
                        'CIRCUIT_OPEN','DISPATCH_CANCELLED','QUOTA_UNAVAILABLE','INVALID_TOKEN_OPTIONS')
                    OR (phase<>'review' AND (
                        run_pk IS NULL OR jsonb_exists(allowed,binding) IS NOT TRUE
                        OR (CASE route WHEN '/v1/chat/completions' THEN binding=chat AND (phase='query' OR prep_chats>0)
                                      WHEN '/v1/embeddings' THEN embeds AND binding=embedding END) IS NOT TRUE
                        OR (outcome='SUCCESS' AND (latency_ms IS NULL OR input_tokens IS NULL
                            OR (route='/v1/chat/completions' AND output_tokens IS NULL)))
                        OR (repetition BETWEEN 1 AND rounds AND
                            CASE phase WHEN 'warmup' THEN embeds AND warmup_index BETWEEN 1 AND warmups
                                       WHEN 'ingestion' THEN builds ELSE true END) IS NOT TRUE
                        OR (phase<>'query' AND (checkpoint_id IS NOT NULL OR attempt_id IS NOT NULL OR case_id IS NOT NULL))
                        OR (phase='query' AND outcome='SUCCESS' AND NOT EXISTS (
                            SELECT FROM eval_case_checkpoints c WHERE c.run_pk=u.run_pk AND c.status='VERIFIED'
                              AND c.checkpoint_id=u.checkpoint_id AND c.attempt_id=u.attempt_id
                              AND c.repetition=u.repetition AND c.case_id=u.case_id
                        ))
                    ))
                    UNION ALL
                    SELECT NULL,NULL,NULL,NULL,NULL,'CONFLICTING_RETRY' FROM calls GROUP BY call_id
                    HAVING count(*) FILTER (WHERE outcome='SUCCESS')>1 OR
                           count(DISTINCT (job_id,run_id,phase,repetition,warmup_index,attempt_id,route,binding))>1
                    UNION ALL
                    SELECT job_id,NULL,NULL,NULL,NULL,'UNVERIFIED_PLAN' FROM checkpoints
                    GROUP BY job_id,total,profile,builds
                    HAVING profile IS NULL OR builds IS NULL OR total<>count(attempt_id)
                    UNION ALL
                    SELECT NULL,NULL,NULL,NULL,NULL,'EMPTY_BATCH' WHERE NOT EXISTS (TABLE jobs)
                )
                SELECT * FROM gaps ORDER BY job_id,phase,repetition,warmup_index,attempt_id,reason LIMIT 100
                """, (rs, i) -> new Gap(rs.getObject(1, UUID.class), rs.getString(2), rs.getObject(3, Integer.class),
                rs.getObject(4, Integer.class), rs.getObject(5, UUID.class), rs.getString(6)),
                ModelStages.definitions(store.mapper), registration, registration);
    }
}
