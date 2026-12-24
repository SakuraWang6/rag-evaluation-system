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
    private final StudyLaunch launch;
    private final StudyManifest manifests;
    private final ProgressStore progress;
    private final StudyMatrix matrix;

    StudyService(JobStore store, StudyLaunch launch, StudyManifest manifests, ProgressStore progress, StudyMatrix matrix) {
        this.matrix = matrix;
        this.progress = progress;
        this.store = store;
        this.jdbc = store.jdbc;
        this.launch = launch;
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

    record StudyPin(UUID study, String owner, String digest) {}

    interface Preparation {
        StudyPin verify();
    }

    private record Preview(StudyPin pin, JsonNode manifest) {}

    private Preview study(UUID id, String owner) {
        var rows = jdbc.queryForList("SELECT manifest,preview_digest FROM eval_studies WHERE study_id=? AND owner_id=?",
                id, owner);
        require(!rows.isEmpty(), 404, "STUDY_NOT_FOUND");
        var row = rows.getFirst();
        JsonNode manifest = store.json(row.get("manifest").toString());
        String digest = StudyManifest.fingerprint(manifest);
        require(digest.equals(row.get("preview_digest")), 409, "PREVIEW_DRIFT");
        return new Preview(new StudyPin(id, owner, digest), manifest);
    }

    ObjectNode preview(UUID id, String owner) {
        var preview = study(id, owner);
        var manifest = preview.manifest();
        var result = store.mapper.createObjectNode().put("study_id", id.toString())
                .put("preview_digest", preview.pin().digest());
        describe(result, manifest);
        return jdbc.queryForObject(StudyApproval.OWNER_PROGRESS + """
                SELECT p.*,study_classification(p.registration_id) AS classification FROM owner_progress p
                """, (rs, n) -> {
            String current = rs.getString("classification");
            result.put("classification", current == null ? result.path("design_classification").textValue() : current);
            return StudyApproval.read(rs).describe(result, result.at("/comparison/conflict").textValue());
        }, id, owner);
    }

    private void describe(ObjectNode result, JsonNode manifest) {
        var comparison = matrix.forRead(manifest);
        result.set("comparison", comparison);
        if (comparison.has("conflict")) {
            // Do not display arbitrary fields or interpret untrusted suite identifiers
            // in the quota query when this registration failed local validation.
            result.putObject("arms");
            result.putArray("domains");
            result.putArray("budgets");
            return;
        }
        result.put("run_count", manifest.required("plans").size())
                .put("queries", manifest.required("queries").longValue())
                .put("prepare_upper_bound", manifest.required("prepare_upper_bound").longValue());
        result.set("arms", manifest.required("arms"));
        result.set("design_classification", manifest.required("classification"));
        result.set("protocol", manifest.at("/analysis/protocol"));
        result.set("analysis", StudyComparison.analysis(manifest.required("analysis")));
        result.set("execution_policy", StudyComparison.executionPolicy(manifest.required("execution_policy")));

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

    // Return work to the caller. The short snapshot transaction (including any grant
    // locks) must have ended before either suite or plan resolution contacts Python.
    private Preparation verification(Preview preview) {
        return () -> {
            manifests.revalidate(preview.manifest());
            return preview.pin();
        };
    }

    private Preview requestedPreview(String owner, JsonNode request) {
        var preview = study(uuid(request, "study_id"), owner);
        String digest = digest(request, "preview_digest");
        require(request.size() == 2 && preview.pin().digest().equals(digest), 409, "PREVIEW_DRIFT");
        return preview;
    }

    @Transactional(readOnly = true)
    Preparation prepareRegistration(String owner, JsonNode request) {
        return verification(requestedPreview(owner, request));
    }

    ObjectNode register(UUID id, String owner, JsonNode request, boolean replay, StudyPin checked) {
        var preview = requestedPreview(owner, request);
        UUID study = preview.pin().study();
        String digest = preview.pin().digest();
        if (!replay) {
            require(preview.pin().equals(checked), 409, "PREVIEW_DRIFT");
            var manifest = preview.manifest();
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

    private record Launch(UUID registration, Preview preview, UUID grant) {}

    private Launch authorizedLaunch(UUID study, String owner, JsonNode request) {
        UUID id = uuid(request, "registration_id");
        String digest = digest(request, "registration_digest");
        var preview = study(study, owner);
        require(request.size() == 2 && preview.pin().digest().equals(digest), 409, "REGISTRATION_DRIFT");
        var approved = jdbc.queryForList("""
                SELECT registration_id FROM experiment_registrations r
                JOIN registration_decisions d USING(registration_id)
                WHERE registration_id=? AND r.study_id=? AND r.registration_digest=? AND d.decision='APPROVED'
                FOR UPDATE OF r
                """, UUID.class, id, study, digest);
        require(!approved.isEmpty(), 403, "APPROVAL_REQUIRED");
        // A separate statement sees a concurrent cancellation committed before we acquired the registration lock.
        require(!cancelled(study), 409, "STUDY_CANCELLED");
        var grants = jdbc.queryForList("""
                SELECT grant_id FROM sealed_test_grants WHERE registration_id=? ORDER BY grant_id
                """, UUID.class, id);
        require(!grants.isEmpty() && grants.size() == preview.manifest().required("suites").size()
                && store.authorized(id, grants.getFirst()), 403, "GRANT_REVOKED");
        return new Launch(id, preview, grants.getFirst());
    }

    @Transactional
    Preparation prepareStart(UUID study, String owner, JsonNode request) {
        return verification(authorizedLaunch(study, owner, request).preview());
    }

    ObjectNode start(UUID study, String owner, JsonNode request, boolean replay, StudyPin checked) {
        // Reacquire registration and grant locks after I/O, including on idempotent replay.
        var authorized = authorizedLaunch(study, owner, request);
        require(replay || authorized.preview().pin().equals(checked), 409, "REGISTRATION_DRIFT");
        var id = authorized.registration();
        var plans = authorized.preview().manifest().required("plans");
        int existing = jdbc.queryForObject("SELECT count(*) FROM eval_jobs WHERE registration_id=?", Integer.class, id);
        require(existing == 0 || existing == plans.size(), 409, "PARTIAL_BATCH");
        if (existing == 0) {
            require(!replay, 409, "BATCH_MISSING");
            launch.enqueue(study, id, owner, plans);
            require(store.authorized(id, authorized.grant()), 403, "GRANT_REVOKED");
        }
        return store.mapper.createObjectNode().put("study_id", study.toString()).put("run_count", plans.size());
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
        store.stopStudy(study, owner, reason);
        return progress(study, owner);
    }

    ObjectNode progress(UUID study, String owner) {
        return progress.read(new ProgressStore.Target(study, false, null, null), owner, false).body();
    }
}
