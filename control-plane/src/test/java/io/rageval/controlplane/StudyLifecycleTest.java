package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.jobs.ReportBarrier;
import java.nio.file.Files;
import java.time.Duration;
import java.time.Instant;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class StudyLifecycleTest extends GovernanceSupport {
    private static final String OWNER = "researcher-1";
    private static final String ROLE = "researcher";
    private static final String API = "/api/v1/";

    private Exchange propose(String resource, ObjectNode request) throws Exception {
        return write(OWNER, ROLE, API + resource, request, randomUUID().toString());
    }

    private ObjectNode approve(ObjectNode registration) throws Exception {
        var body = registration.deepCopy().put("reason", "synthetic rehearsal")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        body.remove("study_id");
        var response = write("reviewer", "approver", API + "grants", body, "approve");
        assertThat(response.status()).as(response.body().toString()).isEqualTo(200);
        return (ObjectNode) response.body();
    }

    private ObjectNode startPair() throws Exception {
        // The spy delegates all non-stubbed keys to the actual private Python HTTP service.
        ENGINE.stop();
        Files.writeString(home.resolve("prepare-sealed"), "");
        ENGINE.start(home, port);
        var request = mapper.readTree(home.resolve("sealed-plans.json").toFile());
        var catalog = write("curator", "custodian", API + "suites", request, "real");
        assertThat(catalog.status()).as(catalog.body().toString()).isEqualTo(201);
        var body = studyBody(List.of(UUID.fromString(catalog.body().required("suite_id").asText())));
        body.putArray("arm_codes").add("A").add("B");
        var study = propose("studies", body);
        assertThat(study.status()).as(study.body().toString()).isEqualTo(201);
        String id = study.body().required("study_id").asText();
        var preview = mapper.createObjectNode().put("study_id", id)
                .put("preview_digest", study.body().required("preview_digest").asText());
        var registered = propose("registrations", preview);
        assertThat(registered.status()).as(registered.body().toString()).isEqualTo(201);
        var registration = (ObjectNode) registered.body();
        approve(registration);
        registration.remove("study_id");
        var response = propose("studies/" + id + "/start", registration);
        assertThat(response.status()).as(response.body().toString()).isEqualTo(202);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        return registration.put("study_id", id);
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void authenticatedPythonCatalogAndWorkerCompleteARealSyntheticPair(boolean expiry) throws Exception {
        var registered = startPair();
        String id = registered.remove("study_id").asText();
        for (String name : List.of("A", "B")) {
            UUID job = jdbc.queryForObject("""
                    SELECT job_id FROM eval_jobs JOIN study_arms USING(arm_id) WHERE arm_code=?
                    """, UUID.class, name);
            dispatch(job);
            expect(job, "COMPLETED");
            ENGINE.verify(home, runId(job));
            assertThat(queries(job)).hasSize(1);
            assertThat(files(run(job), "built")).hasSize(name.equals("A") ? 1 : 0);
        }
        var progress = exchange("GET", API + "studies/" + id, null, headers(OWNER, ROLE));
        assertThat(progress.body().required("completed").intValue()).isEqualTo(2);
        assertThat(progress.body().required("visibility").asText()).isEqualTo("SEALED_PROGRESS_ONLY");
        assertThat(count("""
                SELECT count(*) FROM audit_logs a JOIN eval_runs r ON r.artifact_digest = a.facts_digest
                WHERE a.action='COMPLETED' AND a.registration_id IS NOT NULL
                """)).isEqualTo(2);
        var frozen = freeze(registered, "published");
        var permission = permission(frozen, Instant.now().plusSeconds(600)).put("subject_id", "recipient");
        String access = disclose(permission, "independent");
        String path = API + "studies/" + id + "/report?disclosure_id=" + access
                + "&report_digest=" + frozen.get("report_digest").asText();
        assertThat(read(path).status()).isEqualTo(403);
        var recipient = headers("recipient", ROLE);
        var report = exchange("GET", path, null, recipient);
        assertThat(report.status()).isEqualTo(200);
        assertThat(report.body().at("/domains/0/attribution/upstream_differences").intValue()).isOne();
        assertThat(report.body().at("/domains/0/attribution/scope").asText()).isEqualTo("CONFIGURATION_ONLY");
        var row = report.body().required("case_index").get(0);
        String detail = API + "runs/" + row.required("run_id").asText() + "/cases/" + row.required("case_id").asText()
                + "?repetition=1&disclosure_id=" + access + "&report_digest=" + frozen.required("report_digest").asText();
        var caseView = exchange("GET", detail, null, recipient);
        assertThat(caseView.status()).isEqualTo(200);
        assertThat(caseView.body().at("/comparison/stages/1/first_difference").intValue()).isEqualTo(2);
        assertThat(caseView.body().toString()).doesNotContain("rank-fixture-", "content_sha256");
        UUID grant = jdbc.queryForObject("SELECT grant_id FROM sealed_test_grants", UUID.class);
        String resource = API + "grants/" + grant;
        var auditor = headers("auditor", "approver");
        if (expiry) {
            jdbc.update("UPDATE job_grants SET expires_at=now() WHERE grant_id=?", grant);
        } else {
            String reason = "stop access after controlled inspection";
            var command = mapper.createObjectNode().put("reason", reason);
            var decision = write("reviewer", "approver", resource + "/revoke", command, "end-access");
            assertThat(decision.status()).isEqualTo(200);
            assertThat(write("reviewer", "approver", resource + "/revoke", command, "end-access").body())
                    .isEqualTo(decision.body());
            assertThat(write("reviewer", "approver", resource + "/revoke",
                    command.deepCopy().put("reason", "rewrite"), "end-access").status()).isEqualTo(409);
            ENGINE.stop();
            ENGINE.start(home, port);
            String decisionUrl = resource + "/revocation";
            var record = exchange("GET", decisionUrl, null, auditor);
            assertThat(record.status()).as(record.body().toString()).isEqualTo(200);
            assertThat(record.header("Cache-Control")).isEqualTo("no-store");
            assertThat(record.body().required("reason").asText()).isEqualTo(reason);
            assertThat(record.body().required("revoked_at")).isEqualTo(decision.body().required("revoked_at"));
            assertThat(record.body().required("revoked_by").asText()).isEqualTo("reviewer");
            assertThat(record.body().required("study_id").asText()).isEqualTo(id);
            assertThat(record.body().required("registration_id")).isEqualTo(registered.required("registration_id"));
            assertThat(record.body().required("scope").asText()).isEqualTo("REGISTRATION");
            assertThat(read(decisionUrl).status()).isEqualTo(403);
            assertThat(exchange("GET", decisionUrl, null, headers(OWNER, "approver")).status()).isEqualTo(404);
            assertThat(count("SELECT count(*) FROM execution_revocations")).isOne();
            var audit = exchange("GET", API + "audit-logs?registration_id=" + registered.required("registration_id").asText(),
                    null, auditor);
            assertThat(audit.body().toString()).contains("grant.revoke").doesNotContain(reason);
            assertThat(read(API + "studies/" + id).body().toString()).doesNotContain(reason);
        }
        var status = exchange("GET", resource, null, auditor);
        assertThat(status.body().required("batch_active").asBoolean()).isFalse();
        assertThat(exchange("GET", API + "disclosures/" + access, null, auditor).body().required("active").asBoolean()).isFalse();
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(2);
        assertThat(exchange("GET", path, null, recipient).status()).isEqualTo(403);
        assertThat(exchange("GET", detail, null, recipient).status()).isEqualTo(403);
        assertThat(write("reviewer", "approver", API + "disclosures", permission, "independent").status()).isEqualTo(403);
        assertThat(write("curator", "custodian", API + "reports", registered, "published").status()).isEqualTo(403);
        assertThat(write("reviewer", "approver", API + "disclosures", permission, "new").status()).isEqualTo(403);
    }

    @ParameterizedTest
    @ValueSource(strings = {"receipt", "artifact"})
    void cancellationFencesAllJobsButRetainsEvidenceForReview(String failure) throws Exception {
        var registered = startPair();
        String path = API + "studies/" + registered.remove("study_id").asText();
        UUID job = jdbc.queryForObject("SELECT job_id FROM eval_jobs JOIN study_arms USING(arm_id) WHERE arm_code='A'", UUID.class);
        interrupt(job, failure, 1);
        boolean publication = failure.equals("artifact");
        var original = publication ? artifact(job) : null;
        var body = mapper.createObjectNode().put("reason", "sensitive cancellation");
        String url = path + "/cancel";
        assertThat(write("another", ROLE, url, body, "stop").status()).isEqualTo(404);
        assertThat(write("reviewer", "approver", url, body, "stop").status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM study_cancellations")).isZero();
        var response = write(OWNER, ROLE, url, body, "stop");
        assertThat(response.status()).as(response.body().toString()).isEqualTo(200);
        assertThat(response.body().required("cancellation").asText()).isEqualTo("STOPPED_PENDING_REVIEW");
        assertThat(response.body().required("can_start").booleanValue()).isFalse();
        assertThat(response.body().toString()).doesNotContain("job_id", "case", "score", "sensitive", "mp-", "run_id");
        int events = count("SELECT count(*) FROM run_events");
        for (var key : List.of("stop", "retry")) {
            assertThat(write(OWNER, ROLE, url, body, key).body()).isEqualTo(response.body());
        }
        assertThat(count("SELECT count(*) FROM run_events")).isEqualTo(events);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='CANCELLED'")).isOne();
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='NEEDS_REVIEW'")).isOne();
        assertThat(count("SELECT count(*) FROM study_cancellations")).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.cancel' AND decision='DENY'")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.cancel' AND decision='ALLOW'")).isPositive();
        assertThat(write(OWNER, ROLE, path + "/start", registered, "retry-start").status()).isEqualTo(409);
        assertThat(jobs.claim("new-lease", 2)).isEmpty();
        ENGINE.start(home, port);
        var review = exchange("GET", JOBS + "/" + job + "/review", null, operator());
        assertThat(review.status()).as(review.body().toString()).isEqualTo(200);
        if (publication) {
            assertThat(artifact(job)).isEqualTo(original);
            assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isOne();
            var command = mapper.createObjectNode().put("disposition", "RECONCILE")
                    .put("artifact_digest", review.body().at("/publication/artifact_digest").asText());
            assertThat(change(job, "publication", command).status()).isEqualTo(200);
            assertThat(status(job)).isEqualTo("COMPLETED");
            assertThat(artifact(job)).isEqualTo(original);
        } else {
            assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isOne();
            var row = review.body().at("/attempts/0");
            assertThat(change(job, "resolve", mapper.createObjectNode().put("disposition", "RECEIPT")
                    .put("attempt_id", row.required("attempt_id").asText())
                    .put("evidence_digest", row.required("evidence_digest").asText())).status()).isEqualTo(200);
            assertThat(status(job)).isEqualTo("CANCELLED");
            assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isOne();
        }
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(queries(job)).hasSize(1);
        assertThat(read(path).body().required("cancellation").asText()).isEqualTo("STOPPED");
        assertThat(read(path).body().required("completed").intValue()).isOne();
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
        assertThat(jobs.claim("no-restart", 1)).isEmpty();
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void independentApproverCanRetryOnlyTheStopAfterRevocationOrExpiry(boolean expired) throws Exception {
        var registered = startPair();
        String study = API + "studies/" + registered.required("study_id").asText();
        UUID job = jdbc.queryForObject("""
                SELECT job_id FROM eval_jobs JOIN study_arms USING(arm_id) WHERE arm_code='A'
                """, UUID.class);
        interrupt(job, "receipt", 1);
        assertThat(change(job, "cancel", mapper.createObjectNode()).status()).isEqualTo(200);
        var reason = mapper.createObjectNode().put("reason", "stop sealed comparison");
        assertThat(write(OWNER, ROLE, study + "/cancel", reason, "cancel").status()).isEqualTo(200);
        exhaustStopDeliveries(job);
        UUID grant = jdbc.queryForObject("SELECT grant_id FROM sealed_test_grants", UUID.class);
        if (expired) {
            jdbc.update("UPDATE job_grants SET expires_at=now() WHERE grant_id=?", grant);
        } else {
            assertThat(write("reviewer", "approver", API + "grants/" + grant + "/revoke", reason, "revoke")
                    .status()).isEqualTo(200);
        }
        assertThat(read(study).body().path("approval_status").asText()).isEqualTo(expired ? "EXPIRED" : "REVOKED");
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(403);
        assertThat(exchange("GET", JOBS + "/" + job + "/review", null, operator()).status()).isEqualTo(403);
        retryReviewedStop(job);

        ENGINE.start(home, port);
        dispatcher.tick();
        assertStopAudit(registered.required("registration_id").asText(), job);
        assertThat(mapper.readTree(run(job).resolve("run-record.json").toFile())
                .required("state").asText()).isEqualTo("cancelled");
        assertThat(jobs.claim("no-restart", 1)).isEmpty();
        assertThat(queries(job)).hasSize(1);
    }

    private void exhaustStopDeliveries(UUID job) {
        // Advance only the retry clock after each failed request to the offline engine.
        for (int failure = 1; failure < 5; failure++) {
            int expected = failure;
            await().pollInterval(Duration.ofMillis(25)).until(() -> {
                dispatcher.tick();
                return jdbc.update("UPDATE eval_runs SET stop_due_at=now() WHERE job_id=? AND stop_failures=?",
                        job, expected) == 1;
            });
        }
        await().until(() -> {
            dispatcher.tick();
            return exchange("GET", JOBS + "/" + job, null, operator()).body().has("stop_review_version");
        });
    }

    private void retryReviewedStop(UUID job) throws Exception {
        String path = JOBS + "/" + job;
        var paused = exchange("GET", path, null, operator());
        assertThat(paused.status()).isEqualTo(200);
        var command = mapper.createObjectNode().put("reason", "checked stop only")
                .put("stop_review_version", paused.body().required("stop_review_version").longValue());
        var decision = new HashMap<>(operator());
        decision.put("Idempotency-Key", "stop-after-loss");
        decision.put("If-Match", paused.header("ETag"));
        String retry = path + "/retry-stop";
        assertStopRequiresCurrentVersion(retry, command, decision);
        var oldReview = command.deepCopy().put("stop_review_version", 0);
        assertThat(exchange("POST", retry, oldReview, decision).status()).isEqualTo(409);
        for (var actor : List.of(headers(OWNER, ROLE), headers(OWNER, "approver"), headers("other", ROLE))) {
            actor.put("If-Match", paused.header("ETag"));
            actor.put("Idempotency-Key", "stop-after-loss");
            var denied = exchange("POST", retry, command, actor);
            assertThat(denied.status()).isEqualTo(403);
            assertThat(denied.body().toString()).doesNotContain("stop_review_version", "run_id", "case_id");
        }
        var accepted = exchange("POST", retry, command, decision);
        assertThat(accepted.status()).as(accepted.body().toString()).isEqualTo(200);
        assertThat(accepted.body().required("status").asText()).isEqualTo("CANCELLED");
        assertThat(accepted.body().toString()).doesNotContain("stop_review_version", "case_id", "receipt", "artifact");
        var demoted = new HashMap<>(decision);
        demoted.put("X-Role", ROLE);
        assertThat(exchange("POST", retry, command, demoted).status()).isEqualTo(403);
        assertStopRequiresCurrentVersion(retry, command, decision);
        var replay = exchange("POST", retry, command, decision);
        assertThat(replay.status()).as(replay.body().toString()).isEqualTo(200);
        assertThat(replay.body()).isEqualTo(accepted.body());
        assertThat(exchange("POST", retry, command.deepCopy().put("reason", "changed"), decision).status())
                .isEqualTo(409);
        assertThat(change(job, "retry-stop", command.deepCopy()).status()).isEqualTo(409);
    }

    private void assertStopRequiresCurrentVersion(String retry, ObjectNode command, Map<String, String> decision)
            throws Exception {
        var invalid = new HashMap<>(decision);
        invalid.remove("If-Match");
        assertThat(exchange("POST", retry, command, invalid).status()).isEqualTo(428);
        invalid.put("If-Match", "\"job-v0\"");
        assertThat(exchange("POST", retry, command, invalid).status()).isEqualTo(412);
    }

    private void assertStopAudit(String registration, UUID job) throws Exception {
        String history = API + "audit-logs?registration_id=" + registration;
        await().untilAsserted(() -> assertThat(exchange("GET", history + "&action=STOP_ACK", null, operator())
                .body().at("/items/0/resource_id").asText()).isEqualTo(job.toString()));
        var audit = exchange("GET", history + "&action=retry-stop", null, operator()).body();
        assertThat(audit.toString()).doesNotContain("checked stop only");
        assertThat(audit.required("items")).filteredOn(row -> "ALLOW".equals(row.path("decision").asText()))
                .extracting(row -> row.required("actor_id").asText()).containsExactly("approver-1");
        assertThat(audit.required("items")).filteredOn(row -> "DENY".equals(row.path("decision").asText()))
                .extracting(row -> row.required("reason_code").asText())
                .contains("JOB_FORBIDDEN", "STOP_REVIEW_REQUIRED", "PRECONDITION_FAILED", "IDEMPOTENCY_CONFLICT");
    }

    @Test
    void mixedBatchCancellationPreservesTerminalJobsAndFencesUncertainWork() throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 2)));
        approve(registration);
        String path = API + "studies/" + registration.remove("study_id").asText();
        assertThat(write(OWNER, ROLE, path + "/start", registration, "start").status()).isEqualTo(202);

        // Stage a deterministic worker snapshot. The pair tests exercise the actual receipt and artifact recovery.
        jdbc.update("""
                UPDATE eval_jobs j SET status=f.state,
                    completed=CASE WHEN f.state IN ('PUBLISHING','COMPLETED') THEN total ELSE 0 END,
                    lease_epoch=1, lease_owner=CASE WHEN f.leased THEN 'worker' END,
                    lease_until=CASE WHEN f.leased THEN now()+interval '1 hour' END
                FROM (VALUES ('papers-1-A','COMPLETED',false),('papers-1-B','FAILED',false),
                             ('papers-1-C','RUNNING',true),('papers-2-A','RUNNING',true),
                             ('papers-2-B','NEEDS_REVIEW',false),('papers-2-C','PUBLISHING',true))
                     AS f(experiment,state,leased)
                WHERE j.experiment_id=f.experiment
                """);
        jdbc.update("""
                INSERT INTO eval_runs(job_id,run_id,record_ref,record_state)
                SELECT job_id,experiment_id,'runs/'||experiment_id,'running'
                FROM eval_jobs WHERE status IN ('RUNNING','NEEDS_REVIEW','PUBLISHING')
                """);
        jdbc.update("""
                INSERT INTO eval_case_checkpoints(run_pk,repetition,case_id,seed,attempt_id,lease_epoch,
                                                  binding_digest,status,evidence_digest)
                SELECT r.run_pk,1,'papers-2-Q1',17,gen_random_uuid(),1,?,
                       CASE WHEN j.status='RUNNING' THEN 'IN_FLIGHT' ELSE 'UNKNOWN' END,?
                FROM eval_jobs j JOIN eval_runs r USING(job_id) WHERE experiment_id IN ('papers-2-A','papers-2-B')
                """, EVIDENCE, EVIDENCE);
        jdbc.update("""
                INSERT INTO run_events(study_id,job_id,seq,event_type,completed,total,visibility)
                SELECT study_id,job_id,7,'PUBLISHING',20,60,'SEALED_PROGRESS_ONLY' FROM eval_jobs WHERE status='PUBLISHING'
                """);
        jdbc.update("UPDATE study_event_cursors SET event_seq=7,progress_seq=2,last_completed=20,last_status='RUNNING'");

        var command = mapper.createObjectNode().put("reason", "stop mixed batch");
        var stop = write(OWNER, ROLE, path + "/cancel", command, "stop");
        assertThat(stop.status()).as(stop.body().toString()).isEqualTo(200);
        assertThat(stop.body().required("status").asText()).isEqualTo("STOPPED_PENDING_REVIEW");
        assertThat(stop.body().required("completed").intValue()).isEqualTo(20);
        assertThat(write(OWNER, ROLE, path + "/cancel", command, "stop").body()).isEqualTo(stop.body());
        assertThat(read(path).body()).isEqualTo(stop.body());
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status IN ('COMPLETED','FAILED') AND version=1"))
                .isEqualTo(2);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE lease_owner IS NOT NULL OR lease_until IS NOT NULL"))
                .isZero();
        assertThat(jdbc.queryForList("""
                SELECT experiment_id||' '||status||' '||reason_code FROM eval_jobs WHERE version=2 ORDER BY experiment_id
                """, String.class)).containsExactly("papers-1-C CANCELLED STUDY_CANCELLED",
                "papers-2-A NEEDS_REVIEW UNKNOWN_ATTEMPT", "papers-2-B NEEDS_REVIEW UNKNOWN_ATTEMPT",
                "papers-2-C NEEDS_REVIEW PUBLICATION_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN' AND evidence_digest=?",
                EVIDENCE)).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE version=2 AND reason_code='UNKNOWN_ATTEMPT'"))
                .isOne();
        assertThat(count("""
                SELECT count(*) FROM run_events e JOIN eval_jobs j USING(job_id) JOIN job_audit a USING(job_id)
                WHERE e.seq BETWEEN 8 AND 11 AND e.event_type=j.status AND e.job_status=j.status
                  AND e.completed=20 AND e.total=60 AND e.job_completed=j.completed AND e.job_total=j.total
                  AND e.visibility='SEALED_PROGRESS_ONLY' AND a.action=j.status AND a.reason_code=j.reason_code
                  AND a.decision='ALLOW' AND a.request_id=?
                """, stop.header("X-Trace-Id"))).isEqualTo(4);
        assertThat(count("""
                SELECT count(*) FROM study_event_cursors WHERE event_seq=11 AND progress_seq=3
                    AND last_completed=20 AND last_status='STOPPED_PENDING_REVIEW'
                """)).isOne();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isOne();
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(3);
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void invalidGrantFencesTheWholeStudyAndSignalsOnlyHeldLeases(boolean expired) throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 1), createSuite("finance", 1)));
        approve(registration);
        String path = API + "studies/" + registration.remove("study_id").asText();
        assertThat(write(OWNER, ROLE, path + "/start", registration, "start").status()).isEqualTo(202);
        var lease = jobs.claim("worker", 1).orElseThrow();
        jobs.bind(lease, runId(lease.jobId()));

        // Stage one completed sibling and an in-flight checkpoint at the authorization boundary.
        jdbc.update("""
                UPDATE eval_jobs SET status='COMPLETED', completed=total
                WHERE job_id=(SELECT job_id FROM eval_jobs WHERE status='QUEUED' ORDER BY job_id LIMIT 1)
                """);
        jdbc.update("UPDATE eval_jobs SET status='RUNNING' WHERE job_id=?", lease.jobId());
        jdbc.update("""
                INSERT INTO eval_case_checkpoints(run_pk,repetition,case_id,seed,attempt_id,lease_epoch,
                                                  binding_digest,status,evidence_digest)
                SELECT run_pk,1,'question',17,gen_random_uuid(),?,?, 'IN_FLIGHT',?
                FROM eval_runs WHERE job_id=?
                """, lease.leaseEpoch(), EVIDENCE, EVIDENCE, lease.jobId());
        assertThat(jobs.active(lease)).isTrue();
        UUID other = jdbc.queryForObject("""
                SELECT grant_id FROM job_grants WHERE grant_id<>(SELECT grant_id FROM eval_jobs WHERE job_id=?)
                """, UUID.class, lease.jobId());
        if (expired) {
            jdbc.update("UPDATE job_grants SET expires_at=now() WHERE grant_id=?", other);
        } else {
            var reason = mapper.createObjectNode().put("reason", "stop both domains");
            assertThat(write("reviewer", "approver", API + "grants/" + other + "/revoke", reason, "revoke")
                    .status()).isEqualTo(200);
        }
        assertThat(jobs.active(lease)).isFalse();

        var stops = jobs.sweep();
        assertThat(stops).hasSize(1);
        assertThat(stops.getFirst().jobId()).isEqualTo(lease.jobId());
        assertThat(stops.getFirst().leaseEpoch()).isEqualTo(lease.leaseEpoch());
        assertThat(stops.getFirst().traceId()).isEqualTo(lease.traceId());
        assertThat(jobs.sweep()).isEmpty();
        assertThat(jobs.claim("no-dispatch", 1)).isEmpty();
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='COMPLETED' AND version=1")).isOne();
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE lease_owner IS NOT NULL OR lease_until IS NOT NULL"))
                .isZero();
        assertThat(count("""
                SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN' AND version=2
                    AND reason_code='GRANT_REVOKED' AND evidence_digest=?
                """, EVIDENCE)).isOne();
        assertThat(count("""
                SELECT count(DISTINCT e.job_id) FROM run_events e JOIN eval_jobs j USING(job_id)
                JOIN job_audit a USING(job_id)
                WHERE e.event_type=e.job_status AND e.job_status='NEEDS_REVIEW' AND e.job_status=j.status
                    AND e.completed=10 AND e.total=60 AND e.job_completed=0 AND e.job_total=10
                    AND e.visibility='SEALED_PROGRESS_ONLY' AND a.action=j.status AND a.reason_code=j.reason_code
                    AND a.reason_code='GRANT_REVOKED' AND a.decision='ALLOW'
                """)).isEqualTo(5);
        assertThat(count("SELECT count(DISTINCT seq) FROM run_events WHERE seq BETWEEN 1 AND 12")).isEqualTo(12);
        assertThat(count("""
                SELECT count(*) FROM study_event_cursors WHERE event_seq=12 AND progress_seq=3
                    AND last_completed=10 AND last_status='NEEDS_REVIEW'
                """)).isOne();
        assertThat(count("SELECT count(*) FROM study_cancellations")).isZero();
        var progress = read(path).body();
        assertThat(progress.required("approval_status").asText()).isEqualTo(expired ? "EXPIRED" : "REVOKED");
        assertThat(progress.required("status").asText()).isEqualTo("NEEDS_REVIEW");
        assertThat(progress.required("completed").intValue()).isEqualTo(10);
        assertThat(progress.required("subscription_allowed").booleanValue()).isFalse();
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(6);
    }

    @Test
    void failedStopEventsRollBackJobsAuditCursorAndIdempotencyKey() throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 1)));
        approve(registration);
        String path = API + "studies/" + registration.remove("study_id").asText();
        assertThat(write(OWNER, ROLE, path + "/start", registration, "start").status()).isEqualTo(202);
        var command = mapper.createObjectNode().put("reason", "stop rehearsal");
        jdbc.execute("ALTER TABLE run_events ADD CONSTRAINT fail_stop CHECK (event_type <> 'CANCELLED')");
        try {
            var failed = write(OWNER, ROLE, path + "/cancel", command, "stop");
            assertThat(failed.status()).isEqualTo(503);
            assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED' AND version=1")).isEqualTo(3);
            assertThat(count("SELECT count(*) FROM study_cancellations")).isZero();
            assertThat(count("SELECT count(*) FROM job_audit WHERE action='CANCELLED'")).isZero();
            assertThat(count("SELECT count(*) FROM study_event_cursors WHERE event_seq=3 AND progress_seq=1")).isOne();
            assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='study.cancel'")).isZero();
            assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.cancel' AND decision='DENY'")).isOne();
        } finally {
            jdbc.execute("ALTER TABLE run_events DROP CONSTRAINT fail_stop");
        }
        assertThat(write(OWNER, ROLE, path + "/cancel", command, "stop").status()).isEqualTo(200);
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='CANCELLED'")).isEqualTo(3);
    }

    @Test
    void ownerCanCancelThirtyQueuedJobsByStudyIdOnce() throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 5), createSuite("finance", 5)));
        approve(registration);
        String path = API + "studies/" + registration.remove("study_id").asText();
        assertThat(write(OWNER, ROLE, path + "/start", registration, "start").status()).isEqualTo(202);
        var body = mapper.createObjectNode().put("reason", "stop synthetic rehearsal");
        try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
            var decisions = List.of("same", "same", "other").stream()
                    .map(key -> pool.submit(() -> write(OWNER, ROLE, path + "/cancel", body, key))).toList();
            for (var decision : decisions) {
                var result = decision.get();
                assertThat(result.status()).as(result.body().toString()).isEqualTo(200);
                assertThat(result.body().required("cancellation").asText()).isEqualTo("STOPPED");
            }
        }
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='CANCELLED'")).isEqualTo(30);
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='CANCELLED'")).isEqualTo(30);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(6);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(jobs.claim("other", 1)).isEmpty();
    }

    private Exchange read(String path) throws Exception {
        return exchange("GET", path, null, headers(OWNER, ROLE));
    }

    private ObjectNode freeze(ObjectNode registration, String key) throws Exception {
        var result = write("curator", "custodian", API + "reports", registration, key);
        assertThat(result.status()).as(result.body().toString()).isEqualTo(201);
        assertThat(result.body().path("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(result.body().toString()).doesNotContain("domains", "answer", "run_id");
        return (ObjectNode) result.body();
    }

    private ObjectNode permission(ObjectNode report, Instant expiry) {
        return mapper.createObjectNode().put("registration_id", report.path("registration_id").asText())
                .put("subject_id", OWNER).put("report_digest", report.path("report_digest").asText())
                .put("expires_at", expiry.toString()).put("reason", "check synthetic results");
    }

    private String disclose(ObjectNode approval, String key) throws Exception {
        var response = write("reviewer", "approver", API + "disclosures", approval, key);
        assertThat(response.status()).as(response.body().toString()).isEqualTo(201);
        return response.body().required("disclosure_id").asText();
    }

    private ObjectNode completePair() throws Exception {
        var registered = startPair();
        registered.remove("study_id");
        for (var job : jdbc.queryForList("SELECT job_id FROM eval_jobs ORDER BY experiment_id", UUID.class)) {
            dispatch(job);
            expect(job, "COMPLETED");
        }
        return registered;
    }

    @Test
    void grantRevocationCommitsWhileFreezingAndPreventsPublicationAndReplay() throws Exception {
        var registration = completePair();
        UUID grant = jdbc.queryForObject("SELECT grant_id FROM sealed_test_grants", UUID.class);
        var reason = mapper.createObjectNode().put("reason", "withdraw before freeze");
        try (var pool = Executors.newVirtualThreadPerTaskExecutor(); var barrier = new ReportBarrier(stubPython, true)) {
            var freeze = pool.submit(() -> write("curator", "custodian", API + "reports", registration, "slow"));
            barrier.awaitResponse();
            var revoke = pool.submit(() -> write("reviewer", "approver", API + "grants/" + grant + "/revoke",
                    reason, "revoke"));
            assertThat(revoke.get(3, TimeUnit.SECONDS).status()).isEqualTo(200);
            assertThat(count("SELECT count(*) FROM execution_revocations")).isOne();
            assertThat(freeze.isDone()).isFalse();
            barrier.resume();
            var denied = freeze.get(4, TimeUnit.SECONDS);
            assertThat(denied.status()).isEqualTo(403);
            assertThat(denied.body().required("code").asText()).isEqualTo("GRANT_REVOKED");
            assertThat(write("curator", "custodian", API + "reports", registration, "slow").status()).isEqualTo(403);
            barrier.check();
        }
        assertThat(count("SELECT count(*) FROM study_reports")).isZero();
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='report.freeze'")).isZero();
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE registration_id=? AND action='report.freeze'
                    AND decision='DENY' AND reason_code='GRANT_REVOKED'
                """, UUID.fromString(registration.required("registration_id").asText()))).isEqualTo(2);
    }

    @Test
    void sameKeyFreezesOnlyOnceAndADisclosureCanBeRevokedDuringDelivery() throws Exception {
        var registration = completePair();
        ObjectNode report;
        try (var pool = Executors.newVirtualThreadPerTaskExecutor(); var barrier = new ReportBarrier(stubPython, true)) {
            var first = pool.submit(() -> freeze(registration, "same"));
            barrier.awaitResponse();
            var retry = pool.submit(() -> freeze(registration, "same"));
            barrier.resume();
            report = first.get(4, TimeUnit.SECONDS);
            assertThat(retry.get(4, TimeUnit.SECONDS)).isEqualTo(report);
            var changed = registration.deepCopy().put("registration_digest", EVIDENCE);
            assertThat(write("curator", "custodian", API + "reports", changed, "same").status()).isEqualTo(409);
            barrier.check();
        }
        assertThat(count("SELECT count(*) FROM study_reports")).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='report.freeze' AND reason_code='REPLAY'"))
                .isOne();
        String access = disclose(permission(report, Instant.now().plusSeconds(300)), "disclose");
        String path = API + "studies/" + report.required("study_id").asText() + "/report?disclosure_id=" + access
                + "&report_digest=" + report.required("report_digest").asText();
        try (var pool = Executors.newVirtualThreadPerTaskExecutor(); var barrier = new ReportBarrier(stubPython, false)) {
            var delivery = pool.submit(() -> read(path));
            barrier.awaitResponse();
            var headers = headers("reviewer", "approver");
            headers.put("If-Match", "\"disclosure-v1\"");
            headers.put("Idempotency-Key", "withdraw");
            var revoke = pool.submit(() -> exchange("POST", API + "disclosures/" + access + "/revoke",
                    mapper.createObjectNode().put("reason", "stop delivery"), headers));
            assertThat(revoke.get(3, TimeUnit.SECONDS).status()).isEqualTo(200);
            assertThat(delivery.isDone()).isFalse();
            barrier.resume();
            var denied = delivery.get(4, TimeUnit.SECONDS);
            assertThat(denied.status()).isEqualTo(403);
            assertThat(denied.body().toString()).doesNotContain("domains", "case_index", "report_digest");
            assertThat(read(path).status()).isEqualTo(403);
            barrier.check();
        }
        assertThat(count("SELECT count(*) FROM disclosure_redemptions")).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='report.read' AND decision='DENY'")).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='report.read' AND decision='ALLOW'")).isZero();
    }

    @Test
    void decisionsAreVersionedAndEveryReadRequiresLiveOneTimeAuthorization() throws Exception {
        var registered = completePair();
        var first = freeze(registered, "freeze-A");
        var id = first.required("study_id").asText();
        String studyPath = API + "studies/" + id;
        String report = studyPath + "/report?disclosure_id=";
        assertThat(freeze(registered, "another")).isEqualTo(first);
        assertThat(freeze(registered, "another")).isEqualTo(first);
        String pin = first.required("report_digest").asText();
        var approval = permission(first, Instant.now().plusSeconds(600));
        String disclosures = API + "disclosures";
        assertThat(write(OWNER, "approver", disclosures, approval, "self").status()).isEqualTo(403);
        assertThat(write(OWNER, "approver", disclosures, approval.deepCopy().put("subject_id", "other"),
                "self-owner").status()).isEqualTo(403);
        assertThat(write("reviewer", "approver", disclosures, approval.deepCopy().put("subject_id", "reviewer"),
                "self-recipient").status()).isEqualTo(403);
        String a = disclose(approval, "version-A");
        String versionA = a + "&report_digest=" + pin;
        assertThat(read(report + a).status()).isEqualTo(422);
        assertThat(read(report + versionA + "&download=true").status()).isEqualTo(422);
        assertThat(read(report + versionA + "&report_digest=" + pin).status()).isEqualTo(422);
        assertThat(read(disclosures + "/" + a + "/export").status()).isEqualTo(403);
        assertThat(read(studyPath).body().required("visibility").asText()).isEqualTo("DISCLOSED");
        var replay = home.resolve("replay-disclosure");
        Files.writeString(replay, "");
        var summary = read(report + versionA);
        assertThat(summary.status()).as(summary.body().toString()).isEqualTo(200);
        assertThat(Files.readString(replay)).isEqualTo("403");
        Files.delete(replay);
        var row = summary.body().required("case_index").get(0);
        String run = row.get("run_id").asText();
        String inspect = API + "runs/" + run + "/cases/" + row.required("case_id").asText()
                + "?repetition=1&disclosure_id=";
        var original = read(inspect + versionA);
        assertThat(original.status()).as(original.body().toString()).isEqualTo(200);
        String verdict = "correct".equals(original.body().required("verdict").asText()) ? "incorrect" : "correct";
        ENGINE.stop();
        Files.writeString(home.resolve("review.json"), mapper.createObjectNode().put("run_id", run)
                .put("verdict", verdict).toString());
        ENGINE.start(home, port);
        var second = freeze(registered, "freeze-B");
        assertThat(freeze(registered, "freeze-A")).isEqualTo(first);
        String nextPin = second.required("report_digest").asText();
        assertThat(nextPin).isNotEqualTo(pin);
        assertThat(read(report + a + "&report_digest=" + nextPin).status()).isEqualTo(403);
        assertThat(read(inspect + versionA).body()).isEqualTo(original.body());
        String b = disclose(permission(second, Instant.now().plusSeconds(600)), "version-B");
        String versionB = b + "&report_digest=" + nextPin;
        var changed = read(inspect + versionB);
        assertThat(changed.body().required("verdict").asText()).isEqualTo(verdict);
        assertThat(changed.body().toString()).doesNotContain("restricted-", "gold", "prompt", "rubric");
        var reviewer = headers("reviewer", "approver");
        var versions = exchange("GET", API + "registrations/" + registered.get("registration_id").asText()
                + "/reports", null, reviewer);
        assertThat(versions.body().required("items")).hasSize(2);
        var status = exchange("GET", disclosures + "/" + a, null, reviewer);
        reviewer.put("If-Match", status.header("ETag"));
        reviewer.put("Idempotency-Key", "revoke-A");
        var revoke = exchange("POST", disclosures + "/" + a + "/revoke",
                mapper.createObjectNode().put("reason", "superseded"), reviewer);
        assertThat(revoke.status()).isEqualTo(200);
        assertThat(write("reviewer", "approver", disclosures, approval, "version-A").status()).isEqualTo(403);
        assertThat(read(report + versionA).status()).isEqualTo(403);
        assertThat(read(inspect + versionA).status()).isEqualTo(403);
        assertThat(read(report + versionB).status()).isEqualTo(200);
        assertThat(read(disclosures + "?study_id=" + id).body().required("items")).hasSize(1);
        String brief = disclose(permission(first, Instant.now().plusSeconds(1)), "expiring");
        String temporary = brief + "&report_digest=" + pin;
        org.awaitility.Awaitility.await().atMost(java.time.Duration.ofSeconds(4)).until(() ->
                !jdbc.queryForObject("SELECT EXISTS (SELECT FROM active_disclosures WHERE disclosure_id=?)",
                        Boolean.class, UUID.fromString(brief)));
        assertThat(read(report + temporary).status()).isEqualTo(403);
        assertThat(read(inspect + temporary).status()).isEqualTo(403);

        Files.writeString(home.resolve("managed/reports").resolve(id).resolve(nextPin.substring(7) + ".json"), "{}");
        assertThat(read(report + versionB).status()).isEqualTo(409);
        assertThat(read(inspect + versionB).status()).isEqualTo(409);
        var audit = exchange("GET", API + "audit-logs?registration_id=" + registered.get("registration_id").asText(),
                null, reviewer);
        assertThat(audit.status()).isEqualTo(200);
        assertThat(audit.body().toString()).contains("registration.freeze", "grant.approve", "report.freeze",
                "disclosure.approve", "disclosure.redeem", "report.read", "case.read", "disclosure.export",
                "disclosure.revoke", "ARTIFACT_INVALID", pin, nextPin).doesNotContain("restricted-", "gold", "prompt");
        assertThat(count("SELECT count(*) FROM disclosure_redemptions")).isEqualTo(
                count("SELECT count(*) FROM audit_logs WHERE action='disclosure.redeem' AND decision='ALLOW'"));
    }

    @Test
    void st024StartsOnceAsOneAtomicBatchAndNeverExposesIndividualJobs() throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 5), createSuite("finance", 5)));
        var list = exchange("GET", API + "suites", null, headers(OWNER, ROLE));
        assertThat(list.body().required("items")).hasSize(2);
        assertThat(list.body().toString()).doesNotContain("family_key", "member_id", "release_id", "pool_id");
        String inbox = API + "registrations";
        assertThat(exchange("GET", inbox, null, headers(OWNER, ROLE)).status()).isEqualTo(403);
        var approver = headers("reviewer", "approver");
        assertThat(exchange("GET", inbox, null, approver).body().required("items")).hasSize(1);
        var detail = exchange("GET", inbox + "/" + registration.get("registration_id").asText(), null, approver);
        assertThat(detail.body().required("decision").asText()).isEqualTo("PENDING");
        assertThat(detail.body().toString()).doesNotContain("case_ids", "release_id", "member_id");
        String path = API + "studies/" + registration.required("study_id").asText();
        var preview = exchange("GET", path + "/preview", null, headers(OWNER, ROLE));
        assertThat(preview.body().required("run_count").intValue()).isEqualTo(30);
        assertThat(preview.body().required("queries").intValue()).isEqualTo(300);
        assertThat(preview.body().required("prepare_upper_bound").intValue()).isEqualTo(60);
        assertThat(preview.body().toString()).doesNotContain("finance-1", "case_ids", "experiment_id");
        var request = registration.deepCopy();
        request.remove("study_id");
        assertThat(write(OWNER, ROLE, path + "/start", request, "start").status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        var authorization = approve(registration);
        assertThat(exchange("GET", inbox, null, approver).body().required("items")).isEmpty();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM job_admissions")).isZero();
        assertThat(write("different", ROLE, path + "/start", request, "start").status()).isEqualTo(404);
        try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
            var starts = List.of("start", "start", "other").stream()
                    .map(key -> pool.submit(() -> write(OWNER, ROLE, path + "/start", request, key))).toList();
            for (var start : starts) {
                var result = start.get();
                assertThat(result.status()).as(result.body().toString()).isEqualTo(202);
                assertThat(result.body().required("run_count").intValue()).isEqualTo(30);
            }
        }
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(30);
        assertThat(count("SELECT sum(total) FROM eval_jobs")).isEqualTo(300);
        assertThat(count("SELECT count(*) FROM run_events")).isEqualTo(30);
        assertThat(count("SELECT count(DISTINCT grant_id) FROM eval_jobs")).isEqualTo(2);
        assertThat(count("""
                SELECT count(*) FROM eval_jobs WHERE execution_policy #>> '{index_snapshot,source_job_id}' <> job_id::text
                """)).isEqualTo(10);
        var progress = exchange("GET", path, null, headers(OWNER, ROLE));
        assertThat(progress.header("Cache-Control")).isEqualTo("no-store");
        assertThat(progress.body().size()).isEqualTo(10);
        assertThat(progress.body().required("approval_status").asText()).isEqualTo("APPROVED");
        assertThat(progress.body().required("can_start").booleanValue()).isFalse();
        assertThat(progress.body().required("subscription_allowed").booleanValue()).isTrue();
        assertThat(progress.body().required("visibility").asText()).isEqualTo("SEALED_PROGRESS_ONLY");
        assertThat(progress.body().required("total").intValue()).isEqualTo(300);
        assertThat(read(path + "/events?after=1").status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.events' AND decision='DENY'")).isOne();
        var job = jdbc.queryForObject("SELECT job_id FROM eval_jobs LIMIT 1", UUID.class);
        assertThat(exchange("GET", JOBS + "/" + job, null, headers(OWNER, ROLE)).status()).isEqualTo(403);
        assertThat(exchange("GET", JOBS, null, headers(OWNER, ROLE)).body().required("items")).isEmpty();
        assertThat(exchange("GET", path, null, headers("other", ROLE)).status()).isEqualTo(404);
        assertThat(submit(jdbc.queryForObject("SELECT admission_id FROM eval_jobs LIMIT 1", UUID.class),
                "bypass").status()).isEqualTo(403);
        String grantId = authorization.required("grant_ids").get(0).asText();
        String grantPath = API + "grants/" + grantId;
        assertThat(exchange("GET", grantPath, null, approver).header("ETag")).isEqualTo("\"grant-v1\"");
        var revoke = write("reviewer", "approver", API + "grants/" + grantId + "/revoke",
                mapper.createObjectNode().put("reason", "stop rehearsal"), "stop");
        assertThat(revoke.status()).isEqualTo(200);
        assertThat(exchange("GET", grantPath, null, approver).header("ETag")).isEqualTo("\"grant-v2\"");
        assertThat(write(OWNER, ROLE, path + "/start", request, "start").status()).isEqualTo(403);
        jobs.sweep();
        assertThat(jobs.claim("worker", 1)).isEmpty();
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='NEEDS_REVIEW'")).isEqualTo(30);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(6);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.start' AND reason_code='GRANT_REVOKED'"))
                .isOne();
    }

    @Test
    void stalePreviewPlanOrComparisonCannotBeFrozenOrDispatched() throws Exception {
        var suite = createSuite("finance", 1);
        var proposal = studyBody(List.of(suite));
        var invalid = proposal.deepCopy();
        invalid.withObject("/analysis").remove("primary_metric");
        assertThat(propose("studies", invalid).status()).isEqualTo(422);
        var preview = propose("studies", proposal).body();
        var request = mapper.createObjectNode().put("study_id", preview.required("study_id").asText())
                .put("preview_digest", EVIDENCE);
        assertThat(propose("registrations", request).status()).isEqualTo(409);
        request.set("preview_digest", preview.required("preview_digest"));
        var plan = plans.get("finance-1-B");
        var prior = plan.deepCopy();
        plan.put("system_digest", EVIDENCE);
        assertThat(propose("registrations", request).status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM experiment_registrations")).isZero();
        plans.put("finance-1-B", prior);
        var registration = (ObjectNode) propose("registrations", request).body();
        assertThat(propose("registrations", request).status()).isEqualTo(409);
        approve(registration);
        String study = registration.remove("study_id").asText();
        prior.put("plan_digest", EVIDENCE);
        assertThat(propose("studies/" + study + "/start", registration).status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
    }

    @Test
    void forgedHeadersAndRenamedSourcesCannotCreateAnotherPool() throws Exception {
        var body = suiteBody("papers", 1);
        var fake = headers("custodian-1", "custodian");
        fake.put("X-Proxy-Secret", "invalid");
        assertThat(exchange("POST", API + "suites", body, fake).status()).isEqualTo(401);
        assertThat(propose("suites", body).status()).isEqualTo(403);
        var first = write("custodian-1", "custodian", API + "suites", body, "add");
        assertThat(first.status()).isEqualTo(201);
        assertThat(write("custodian-1", "custodian", API + "suites", body, "add").body()).isEqualTo(first.body());
        var renamed = suiteBody("renamed", 1);
        var original = suites.get("papers").required("members").get(0).required("source_digest").asText();
        ((ObjectNode) suites.get("renamed").required("members").get(0)).put("source_digest", original);
        for (String arm : List.of("A","B","C")) {
            plans.get("renamed-1-" + arm).put("source_sha256", original);
        }
        assertThat(write("custodian-1", "custodian", API + "suites", renamed, "another").status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM holdout_pools")).isOne();
        assertThat(count("SELECT count(*) FROM document_families")).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE actor_id='anonymous' AND decision='DENY'")).isOne();
    }
}
