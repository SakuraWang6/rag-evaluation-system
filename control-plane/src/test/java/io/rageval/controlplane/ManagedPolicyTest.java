package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import java.nio.file.Files;
import java.time.Duration;
import java.util.HashMap;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class ManagedPolicyTest extends ManagedTestSupport {
    @Test
    void anUnboundStoredAdmissionCannotStartANewDevelopmentRun() throws Exception {
        var plan = python.resolve("one");
        plan.withObject("/research").put("synthetic", false);
        var id = admit(plan, randomUUID(), null);
        var body = mapper.createObjectNode().put("admission_id", id.toString());
        var response = exchange("POST", JOBS, body, java.util.Map.of(
                "X-Principal-Id", "researcher-1", "X-Role", "researcher",
                "X-Proxy-Secret", PROXY, "Idempotency-Key", randomUUID().toString()));
        assertThat(response.status()).isEqualTo(409);
        assertThat(response.body().path("code").asText()).isEqualTo("UNPUBLISHED_PLAN");
        assertThat(submit(id, randomUUID().toString()).status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
    }

    @Test
    void acceptanceChecksTheOriginalGrantAndLiveLeaseBeforeBinding() throws Exception {
        seal();
        UUID job = submit(admit("one"));
        jobs.claim("first", 1).orElseThrow();
        var body = mapper.createObjectNode().put("registration_id", registration.toString())
                .put("grant_id", randomUUID().toString());
        assertThat(callback(job, "POST", "admit", body).status()).isEqualTo(403);
        body.put("grant_id", grant.toString());
        jdbc.update("UPDATE job_grants SET revoked_at=now() WHERE grant_id=?", grant);
        assertThat(callback(job, "POST", "admit", body).status()).isEqualTo(403);
        assertThat(callback(job, "POST", "admit", body).status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(status(job)).isEqualTo("NEEDS_REVIEW");
    }

    @Test
    void aDifferentReleaseDigestBlocksDispatchBeforeCreatingARun() throws Exception {
        var plan = python.resolve("one").put("release_digest", "0".repeat(64));
        UUID job = submit(admit(plan, randomUUID(), null));
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(run(job).resolve("run-record.json")).doesNotExist();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints")).isZero();
    }

    @Test
    void bothSharingAdmissionsCanBeFrozenBeforeEitherJobExists() throws Exception {
        seal();
        var pair = mapper.createObjectNode().put("group_id", randomUUID().toString());
        pair.putArray("experiment_ids").add("A").add("B");
        var sourceAdmission = admit(python.resolve("A"), randomUUID(), pair);
        var targetAdmission = admit(python.resolve("B"), randomUUID(), pair);
        var source = submit(sourceAdmission);
        var target = submit(targetAdmission);
        assertThat(jobs.claim("source", 2).orElseThrow().jobId()).isEqualTo(source);
        assertThat(jobs.claim("consumer", 2)).isEmpty();
        assertThat(jdbc.queryForObject("""
                SELECT execution_policy #>> '{index_snapshot,source_job_id}' FROM eval_jobs WHERE job_id=?
                """, String.class, target)).isEqualTo(source.toString());
    }

    @ParameterizedTest
    @ValueSource(strings = {"CANCELLED", "FAILED"})
    void unavailableSourceEndsThePairWithoutRebuilding(String terminal) throws Exception {
        seal();
        var pair = mapper.createObjectNode().put("group_id", randomUUID().toString());
        pair.putArray("experiment_ids").add("A").add("B");
        UUID source = submit(admit(python.resolve("A"), randomUUID(), pair));
        UUID target = submit(admit(python.resolve("B"), randomUUID(), pair));
        jdbc.update("UPDATE eval_jobs SET status=? WHERE job_id=?", terminal, source);
        jobs.sweep();
        jobs.sweep();
        assertThat(status(target)).isEqualTo("FAILED");
        assertThat(count("SELECT count(*) FROM job_audit WHERE job_id=? AND reason_code='INDEX_SOURCE_UNAVAILABLE'",
                target)).isOne();
        assertThat(jobs.claim("consumer", 2)).isEmpty();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
    }

    @Test
    void operatorReceiptRequiresTheExactOriginalPersistedCase() throws Exception {
        seal();
        UUID job = submit(admit("model"));
        interrupt(job, "receipt", 1);
        // Simulate a storage outage. No attempt ID or digest is read from the fixture.
        var directory = home.resolve("managed").resolve(runId(job)).resolve("receipts");
        var offline = Files.move(directory, directory.resolveSibling("offline"));
        expire(job);
        ENGINE.start(home, port);
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        String url = JOBS + "/" + job + "/review";
        for (String role : new String[]{"researcher", "approver"}) {
            var owner = Map.of("X-Principal-Id", "researcher-1", "X-Role", role, "X-Proxy-Secret", PROXY);
            assertThat(exchange("GET", url, null, owner).status()).isEqualTo(403);
        }
        var missing = exchange("GET", url, null, operator());
        assertThat(missing.status()).as(missing.body().toString()).isEqualTo(200);
        var row = missing.body().at("/attempts/0");
        assertThat(row.required("receipt_state").asText()).isEqualTo("MISSING");
        assertThat(row.required("dispatch_evidence").asBoolean()).isTrue();
        UUID original = UUID.fromString(row.required("attempt_id").asText());
        assertThat(resolve(job, original, "RECEIPT").status()).isEqualTo(409);
        assertThat(resolve(job, original, "NOT_DISPATCHED").status()).isEqualTo(409);
        Files.move(offline, directory);
        var found = exchange("GET", url, null, operator());
        assertThat(found.body().toString()).doesNotContain("case_id", "receipt_ref", "private-answer",
                "gold", "token", "private-prompt", "managed/", "path", "binding_digest");
        assertThat(found.body().at("/attempts/0/receipt_state").asText()).isEqualTo("VERIFIED");
        assertThat(resolve(job, original, "RECEIPT").status()).isEqualTo(409);
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(count("SELECT completed FROM eval_jobs")).isZero();
        var decision = mapper.createObjectNode().put("disposition", "RECEIPT")
                .put("attempt_id", original.toString()).put("evidence_digest", found.body().at("/attempts/0/evidence_digest").asText());
        assertThat(change(job, "resolve", decision).status()).isEqualTo(200);
        // Even after an approval, loss before resume must not start a replacement query.
        Files.move(directory, offline);
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(200);
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(exchange("GET", url, null, operator()).body().at("/attempts/0/previously_attested").asBoolean()).isTrue();
        assertThat(resolve(job, original, "NOT_DISPATCHED").status()).isEqualTo(409);
        Files.move(offline, directory);
        assertThat(change(job, "resolve", decision).status()).isEqualTo(200);
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(200);
        dispatch(job);
        expect(job, "COMPLETED");
        assertThat(queries(job)).hasSize(1);
        assertThat(requests).hasSize(1);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE attempt_id=? AND status='VERIFIED'",
                original)).isOne();
        assertThat(count("SELECT count(*) FROM job_grants WHERE grant_id=?", grant)).isOne();
        assertThat(count("SELECT count(*) FROM job_audit WHERE job_id=? AND decision='DENY' AND action='review'", job))
                .isEqualTo(2);
        assertThat(count("SELECT count(*) FROM job_audit WHERE job_id=? AND decision='ALLOW' AND action='RECEIPT'", job))
                .isEqualTo(2);
        ENGINE.verify(home, runId(job));
    }

    @ParameterizedTest
    @ValueSource(booleans = {true, false})
    void publicationReviewNeverStartsAWorkerOrMutatesTheOriginal(boolean restore) throws Exception {
        seal();
        UUID job = submit(admit("model"));
        interrupt(job, "artifact", 1);
        var manifest = run(job).resolve("artifact-v2/artifact.json");
        byte[] published = Files.readAllBytes(manifest);
        var modified = Files.getLastModifiedTime(manifest);
        var offline = Files.move(manifest, manifest.resolveSibling("offline"));
        expire(job);
        ENGINE.start(home, port);
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isZero();
        var url = JOBS + "/" + job + "/review";
        var blocked = exchange("GET", url, null, operator());
        assertThat(blocked.body().at("/publication/state").asText()).as(blocked.body().toString()).isEqualTo("INVALID");
        assertThat(blocked.body().required("attempts")).isEmpty();
        var invalid = mapper.createObjectNode().put("disposition", "RECONCILE").put("artifact_digest", EVIDENCE);
        assertThat(change(job, "publication", invalid).status()).isEqualTo(409);
        assertThat(callback(job, "PUT", "artifact", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isZero();
        if (restore) {
            Files.move(offline, manifest);
            assertThat(change(job, "publication", invalid).status()).isEqualTo(409);
            var review = exchange("GET", url, null, operator());
            assertThat(review.body().at("/publication/state").asText()).as(review.body().toString()).isEqualTo("VERIFIED");
            assertThat(review.body().toString()).doesNotContain("metrics", "artifact_ref", "receipt_ref", "case_id");
            String pin = review.body().at("/publication/artifact_digest").asText();
            var headers = new HashMap<>(operator());
            headers.put("If-Match", review.header("ETag"));
            headers.put("Idempotency-Key", randomUUID().toString());
            var decision = invalid.deepCopy().put("artifact_digest", pin);
            for (int i = 0; i < 2; i++) {
                var result = exchange("POST", JOBS + "/" + job + "/publication", decision, headers);
                assertThat(result.status()).as(result.body().toString()).isEqualTo(200);
                assertThat(result.body().path("status").asText()).isEqualTo("COMPLETED");
            }
            assertThat(count("SELECT count(*) FROM eval_run_metrics_index WHERE artifact_digest=?", pin)).isGreaterThanOrEqualTo(7);
            assertThat(count("SELECT count(*) FROM run_events WHERE event_type='COMPLETED'")).isOne();
            assertThat(Files.readAllBytes(manifest)).isEqualTo(published);
            assertThat(Files.getLastModifiedTime(manifest)).isEqualTo(modified);
            ENGINE.verify(home, runId(job));
        } else {
            assertThat(change(job, "publication", mapper.createObjectNode().put("disposition", "TERMINATE")).status())
                    .isEqualTo(200);
            assertThat(status(job)).isEqualTo("FAILED");
            assertThat(count("SELECT count(*) FROM eval_runs WHERE record_state='quarantined'")).isOne();
            assertThat(count("SELECT count(*) FROM job_audit WHERE action='PUBLICATION_TERMINATE' AND decision='ALLOW'")).isOne();
            assertThat(Files.readAllBytes(offline)).isEqualTo(published);
        }
        assertThat(count("SELECT lease_epoch FROM eval_jobs")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
        assertThat(requests).hasSize(1);
        assertThat(queries(job)).hasSize(1);
    }

    @Test
    void managementReauthorizesReplaysAndChecksEtagsOnlyForNewMutations() throws Exception {
        UUID job = submit(admit("one"));
        String path = JOBS + "/" + job;
        var headers = new HashMap<>(operator());
        headers.remove("X-Proxy-Secret");
        assertThat(exchange("GET", path, null, headers).status()).isEqualTo(401);
        headers.put("X-Proxy-Secret", PROXY);
        headers.put("X-Role", "researcher");
        assertThat(exchange("GET", path, null, headers).status()).isEqualTo(403);
        headers.put("X-Principal-Id", "researcher-1");
        String etag = exchange("GET", path, null, headers).header("ETag");
        headers.put("Idempotency-Key", randomUUID().toString());
        var reason = mapper.createObjectNode().put("reason", "test cancellation");
        assertThat(exchange("POST", path + "/cancel", reason, headers).status()).isEqualTo(428);
        headers.put("If-Match", "\"job-v0\"");
        assertThat(exchange("POST", path + "/cancel", reason, headers).status()).isEqualTo(412);
        headers.put("If-Match", etag);
        for (int i = 0; i < 2; i++) {
            var cancelled = exchange("POST", path + "/cancel", reason, headers);
            assertThat(cancelled.status()).isEqualTo(200);
            assertThat(cancelled.body().path("status").asText()).isEqualTo("CANCELLED");
        }
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='CANCELLED'")).isOne();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(jobs.claim("owner", 2)).isEmpty();
    }

    @Test
    void cancellationAfterProcessLossStopsTheBoundRunOnRestart() throws Exception {
        UUID job = submit(admit("one"));
        interrupt(job, "receipt", 1);
        assertThat(change(job, "cancel", mapper.createObjectNode()).status()).isEqualTo(200);
        ENGINE.start(home, port);
        await().atMost(Duration.ofSeconds(10)).until(() -> {
            dispatcher.tick();
            return count("SELECT count(*) FROM eval_runs WHERE record_state='cancelled'") == 1;
        });
        assertThat(status(job)).isEqualTo("CANCELLED");
        assertThat(mapper.readTree(run(job).resolve("run-record.json").toFile()).path("state").asText())
                .isEqualTo("cancelled");
        assertThat(count("SELECT count(*) FROM job_audit WHERE action='STOP_ACK'")).isOne();
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isZero();
        assertThat(queries(job)).hasSize(1);
    }

    @Test
    void oneRevokedSuiteStopsTheWholeRegistrationIncludingAnIdempotentReplay() throws Exception {
        seal();
        UUID admission = admit("one");
        String key = randomUUID().toString();
        var accepted = submit(admission, key);
        UUID job = UUID.fromString(accepted.body().required("job_id").asText());
        assertThat(exchange("GET", JOBS + "/" + job, null, Map.of("X-Principal-Id", "researcher-1",
                "X-Role", "researcher", "X-Proxy-Secret", PROXY)).status()).isEqualTo(403);
        suite = randomUUID();
        seal();
        jdbc.update("UPDATE job_grants SET revoked_at=now() WHERE grant_id=?", grant);
        assertThat(submit(admission, key).status()).isEqualTo(403);
        dispatcher.tick();
        expect(job, "NEEDS_REVIEW");
        assertThat(count("SELECT lease_epoch FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(count("SELECT count(*) FROM job_grants")).isEqualTo(2);
        // This scheduler-only fixture has a job cursor but no owner preview. Revocation
        // must still publish one coherent event from the admitted job totals.
        assertThat(count("SELECT count(*) FROM eval_studies WHERE study_id=?", study)).isZero();
        assertThat(count("""
                SELECT count(*) FROM run_events e JOIN study_event_cursors c USING(study_id)
                JOIN job_audit a USING(job_id)
                WHERE e.job_id=? AND e.seq=2 AND c.event_seq=e.seq AND e.event_type='NEEDS_REVIEW'
                    AND e.job_status=e.event_type AND c.last_status=e.job_status
                    AND e.completed=e.job_completed AND e.total=e.job_total AND c.last_completed=e.completed
                    AND e.visibility='SEALED_PROGRESS_ONLY' AND a.action=e.event_type
                    AND a.decision='ALLOW' AND a.reason_code='GRANT_REVOKED'
                """, job)).isOne();
    }
}
