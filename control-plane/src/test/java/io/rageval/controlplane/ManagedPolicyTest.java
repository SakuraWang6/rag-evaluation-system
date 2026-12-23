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
        UUID job = submit(admit("one"));
        interrupt(job, "receipt", 1);
        var proof = mapper.readTree(home.resolve("lost").toFile());
        var path = home.resolve(proof.required("receipt_ref").asText());
        var offline = Files.move(path, path.resolveSibling("offline"));
        expire(job);
        ENGINE.start(home, port);
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        UUID original = jdbc.queryForObject(
                "SELECT attempt_id FROM eval_case_checkpoints WHERE status='UNKNOWN'", UUID.class);
        Files.move(offline, path);
        // An operator may request re-verification. The decision alone never verifies a case.
        assertThat(resolve(job, original, "RECEIPT").status()).isEqualTo(200);
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(200);
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(count("SELECT completed FROM eval_jobs")).isZero();
        assertThat(queries(job)).hasSize(1);
        var decision = mapper.createObjectNode().put("disposition", "RECEIPT")
                .put("attempt_id", original.toString()).put("evidence_digest", proof.required("receipt_digest").asText());
        assertThat(change(job, "resolve", decision).status()).isEqualTo(200);
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(200);
        dispatch(job);
        expect(job, "COMPLETED");
        assertThat(queries(job)).hasSize(1);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE attempt_id=? AND status='VERIFIED'",
                original)).isOne();
        assertThat(count("SELECT count(*) FROM job_grants WHERE grant_id=?", grant)).isOne();
        ENGINE.verify(home, runId(job));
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
    }
}
