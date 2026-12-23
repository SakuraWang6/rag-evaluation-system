package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** An approved batch remains inert until its owner explicitly starts the entire study. */
@Component
@Transactional(propagation = Propagation.MANDATORY)
class StudyService {
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final JobAdmission admission;
    private final StudyManifest manifests;
    private final ProgressStore progress;

    StudyService(JobStore store, JobAdmission admission, StudyManifest manifests, ProgressStore progress) {
        this.progress = progress;
        this.store = store;
        this.jdbc = store.jdbc;
        this.admission = admission;
        this.manifests = manifests;
    }

    ObjectNode create(UUID id, String owner, JsonNode request, boolean replay) {
        if (!replay) {
            var manifest = manifests.build(id, owner, request);
            jdbc.update("""
                    INSERT INTO eval_studies(study_id,owner_id,preview_digest,manifest) VALUES (?,?,?,?::jsonb)
                    """, id, owner, StudyManifest.fingerprint(manifest), manifest.toString());
            manifest.required("arms").fields().forEachRemaining(arm -> jdbc.update("""
                    INSERT INTO study_arms(study_id,arm_code,config_digest) VALUES (?,?,?)
                    """, id, arm.getKey(), arm.getValue().textValue()));
        }
        return preview(id, owner);
    }

    private JsonNode study(UUID id, String owner) {
        var rows = jdbc.queryForList("SELECT manifest,preview_digest FROM eval_studies WHERE study_id=? AND owner_id=?",
                id, owner);
        require(!rows.isEmpty(), 404, "STUDY_NOT_FOUND");
        var row = rows.getFirst();
        JsonNode manifest = store.json(row.get("manifest").toString());
        require(StudyManifest.fingerprint(manifest).equals(row.get("preview_digest")), 409, "PREVIEW_DRIFT");
        return manifest;
    }

    ObjectNode preview(UUID id, String owner) {
        JsonNode manifest = study(id, owner);
        var result = store.mapper.createObjectNode().put("study_id", id.toString())
                .put("preview_digest", StudyManifest.fingerprint(manifest));
        describe(result, manifest);
        return jdbc.queryForObject(StudyApproval.OWNER_PROGRESS + """
                SELECT p.*,study_classification(p.registration_id) AS classification FROM owner_progress p
                """, (rs, n) -> {
            String current = rs.getString("classification");
            result.put("classification", current == null ? manifest.required("classification").textValue() : current);
            return StudyApproval.read(rs).describe(result);
        }, id, owner);
    }

    private void describe(ObjectNode result, JsonNode manifest) {
        result.put("run_count", manifest.required("plans").size())
                .put("queries", manifest.required("queries").longValue())
                .put("prepare_upper_bound", manifest.required("prepare_upper_bound").longValue());
        result.set("arms", manifest.required("arms"));
        result.set("design_classification", manifest.required("classification"));
        var comparison = StudyComparison.forRead(manifest);
        if (!comparison.has("conflict")) {
            result.set("protocol", StudyProtocol.frozen(manifest.required("analysis")).definition());
            result.set("analysis", StudyComparison.analysis(manifest.required("analysis")));
            result.set("execution_policy", StudyComparison.executionPolicy(manifest.required("execution_policy")));
        }
        result.set("comparison", comparison);

        // Quota is a live balance. It may change independently of the signed-off comparison.
        var domains = result.putArray("domains");
        manifest.required("suites").forEach(s -> domains.add(s.required("domain")));
        var budgets = result.putArray("budgets");
        jdbc.query("""
                SELECT s.suite_id,greatest(0,p.batch_limit-count(g.grant_id))
                FROM jsonb_to_recordset(?::jsonb) AS s(suite_id uuid,pool_id uuid)
                JOIN holdout_pools p USING(pool_id) LEFT JOIN sealed_test_grants g USING(pool_id)
                GROUP BY s.suite_id,p.batch_limit ORDER BY s.suite_id
                """, rs -> {
            budgets.addObject().put("suite_id", rs.getString(1)).put("batches_remaining", rs.getInt(2));
        }, manifest.required("suites").toString());
    }

    ObjectNode register(UUID id, String owner, JsonNode request, boolean replay) {
        UUID study = uuid(request, "study_id");
        var manifest = study(study, owner);
        var digest = digest(request, "preview_digest");
        require(request.size() == 2 && StudyManifest.fingerprint(manifest).equals(digest), 409, "PREVIEW_DRIFT");
        if (!replay) {
            manifests.revalidate(manifest);
            int created = jdbc.update("""
                    INSERT INTO experiment_registrations(registration_id,study_id,registered_by,registration_digest,manifest)
                    VALUES (?,?,?,?,?::jsonb) ON CONFLICT (study_id) DO NOTHING
                    """, id, study, owner, digest, manifest.toString());
            require(created == 1, 409, "STUDY_FROZEN");
            for (var suite : manifest.required("suites")) {
                jdbc.update("""
                        INSERT INTO registration_suites(registration_id,suite_id,pool_id,manifest_digest,batch_id)
                        VALUES (?,?,?,?,?)
                        """, id, uuid(suite,"suite_id"), uuid(suite,"pool_id"), digest(suite,"manifest_digest"),
                        uuid(suite,"batch_id"));
            }
        }
        return store.mapper.createObjectNode().put("study_id", study.toString())
                .put("registration_id", id.toString()).put("registration_digest", digest);
    }

    ObjectNode pending() {
        var result = store.mapper.createObjectNode();
        var items = result.putArray("items");
        jdbc.query("""
                SELECT r.registration_id,r.registration_digest,r.registered_by
                FROM experiment_registrations r LEFT JOIN registration_decisions d USING(registration_id)
                WHERE d.decision IS NULL ORDER BY r.registered_at,r.registration_id
                """, rs -> {
            items.addObject().put("registration_id", rs.getString(1)).put("registration_digest", rs.getString(2))
                    .put("registered_by", rs.getString(3));
        });
        return result;
    }

    ObjectNode registration(UUID id) {
        var rows = jdbc.queryForList("""
                SELECT r.study_id, r.registration_digest, r.manifest, d.decision,
                       study_classification(r.registration_id) AS classification
                FROM experiment_registrations r LEFT JOIN registration_decisions d USING (registration_id)
                WHERE r.registration_id=?
                """, id);
        require(!rows.isEmpty(), 404, "REGISTRATION_NOT_FOUND");
        var row = rows.getFirst();
        JsonNode manifest = store.json(row.get("manifest").toString());
        var result = store.mapper.createObjectNode().put("registration_id", id.toString())
                .put("study_id", row.get("study_id").toString())
                .put("registration_digest", row.get("registration_digest").toString())
                .put("decision", row.get("decision") == null ? "PENDING" : row.get("decision").toString());
        require(StudyManifest.fingerprint(manifest).equals(row.get("registration_digest")), 409, "REGISTRATION_DRIFT");
        describe(result, manifest);
        result.put("classification", row.get("classification").toString());
        jdbc.query("""
                SELECT reference_registration_id,exception_reason,exception_digest
                FROM exception_requests WHERE registration_id=?
                """, rs -> {
            result.put("reference_registration_id",rs.getString(1)).put("exception_reason", ExceptionService.displayReason(rs.getString(2)))
                    .put("exception_digest",rs.getString(3));
        }, id);
        return result;
    }

    ObjectNode start(UUID study, String owner, JsonNode request, boolean replay) {
        UUID id = uuid(request, "registration_id");
        String digest = digest(request, "registration_digest");
        var manifest = study(study, owner);
        require(request.size() == 2 && StudyManifest.fingerprint(manifest).equals(digest), 409, "REGISTRATION_DRIFT");
        require(Boolean.TRUE.equals(jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM experiment_registrations r JOIN registration_decisions d USING(registration_id)
                  WHERE registration_id=? AND r.study_id=? AND r.registration_digest=? AND d.decision='APPROVED')
                """, Boolean.class, id, study, digest)), 403, "APPROVAL_REQUIRED");
        // Fail locally even during an engine outage. Recheck under the row lock after I/O.
        require(!cancelled(study), 409, "STUDY_CANCELLED");
        if (!replay) {
            manifests.revalidate(manifest);
        }
        jdbc.queryForObject("SELECT registration_id FROM experiment_registrations WHERE registration_id=? FOR UPDATE",
                UUID.class, id);
        require(!cancelled(study), 409, "STUDY_CANCELLED");
        var grants = jdbc.queryForList("""
                SELECT grant_id FROM sealed_test_grants WHERE registration_id=? ORDER BY grant_id
                """, UUID.class, id);
        require(grants.size() == manifest.required("suites").size() && store.authorized(id, grants.getFirst()),
                403, "GRANT_REVOKED");
        var plans = manifest.required("plans");
        int existing = jdbc.queryForObject("SELECT count(*) FROM eval_jobs WHERE registration_id=?", Integer.class, id);
        require(existing == 0 || existing == plans.size(), 409, "PARTIAL_BATCH");
        if (existing == 0) {
            require(!replay, 409, "BATCH_MISSING");
            for (var plan : plans) {
                admit(study, id, owner, plan);
            }
        }
        return store.mapper.createObjectNode().put("study_id", study.toString()).put("run_count", plans.size());
    }

    private void admit(UUID study, UUID registration, String owner, JsonNode item) {
        var expected = item.required("expected");
        UUID admissionId = UUID.randomUUID();
        int inserted = jdbc.update("""
                INSERT INTO job_admissions (admission_id,owner_id,study_id,registration_id,suite_id,member_id,
                    arm_id,grant_id,experiment_id,plan_ref,plan_digest,execution_policy,expected)
                SELECT ?,?,?,g.registration_id,g.suite_id,m.member_id,a.arm_id,g.grant_id,?,?,?,?::jsonb,p.expected
                FROM sealed_test_grants g JOIN grant_arms ga USING (grant_id,pool_id)
                JOIN study_arms a USING (arm_id,config_digest)
                JOIN suite_members m ON m.suite_id = g.suite_id
                JOIN suite_plans p ON p.member_id=m.member_id AND p.arm_code=a.arm_code
                WHERE g.registration_id=? AND g.suite_id=? AND m.member_id=? AND a.arm_code=?
                    AND a.config_digest=? AND p.expected=?::jsonb AND p.batch_id=?
                """, admissionId, owner, study, expected.required("experiment_id").asText(),
                expected.required("plan_ref").asText(), digest(expected,"plan_digest"), item.required("policy").toString(),
                registration, uuid(item,"suite_id"), uuid(item,"member_id"), item.required("arm_code").asText(),
                digest(expected,"config_digest"), expected.toString(),
                uuid(item, "batch_id"));
        require(inserted == 1, 409, "INVALID_ALLOCATION");
        admission.startStudyMember(admissionId, study, owner);
    }

    private boolean cancelled(UUID study) {
        return jdbc.queryForObject("SELECT EXISTS(SELECT FROM study_cancellations WHERE study_id=?)",
                Boolean.class, study);
    }

    ObjectNode cancel(UUID study, String owner, JsonNode body) {
        require(body.size() == 1, 422, "INVALID_REQUEST");
        String reason = field(body, "reason");
        // Serialize with start. Lock every job before appending events that take the study cursor.
        var registration = jdbc.queryForList("""
                SELECT registration_id FROM experiment_registrations WHERE study_id=? AND registered_by=? FOR UPDATE
                """, UUID.class, study, owner);
        require(registration.size() == 1, 404, "STUDY_NOT_FOUND");
        if (cancelled(study)) {
            return progress(study, owner);
        }
        var jobs = store.find("WHERE j.study_id=? ORDER BY j.job_id FOR UPDATE OF j", study);
        require(!jobs.isEmpty() && jobs.stream().anyMatch(job -> !JobStore.TERMINAL.contains(job.status())),
                409, "NO_ACTIVE_BATCH");
        jdbc.update("INSERT INTO study_cancellations(study_id,requested_by,reason) VALUES (?,?,?)",
                study, owner, reason);
        for (var job : jobs) {
            if (JobStore.TERMINAL.contains(job.status())) {
                continue;
            }
            if (store.publicationStarted(job)) {
                // Fence the old lease. Only reconciliation of the original artifact is allowed.
                store.stop(job, "NEEDS_REVIEW", "PUBLICATION_REVIEW");
            } else if (jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                        WHERE job_id=? AND status IN ('IN_FLIGHT','UNKNOWN'))
                    """, Boolean.class, job.id())) {
                store.stop(job, "NEEDS_REVIEW", "UNKNOWN_ATTEMPT");
            } else {
                store.stop(job, "CANCELLED", "STUDY_CANCELLED");
            }
        }
        return progress(study, owner);
    }

    ObjectNode progress(UUID study, String owner) {
        study(study, owner);
        return progress.read(new ProgressStore.Target(study, false, null, null), owner, false).body();
    }
}
