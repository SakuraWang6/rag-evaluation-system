package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.jobs.ReportBarrier;
import java.nio.file.Files;
import java.time.Instant;
import java.util.List;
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
