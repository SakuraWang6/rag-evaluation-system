package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Files;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.dao.DataIntegrityViolationException;

class ManagedJobsTest extends ManagedTestSupport {
    @Test
    void parallelSubmissionBindsOneRunAndRejectsChangedPayload() throws Exception {
        UUID admission = admit("one");
        String key = randomUUID().toString();
        var results = new ArrayList<Future<Exchange>>();
        try (var executor = Executors.newVirtualThreadPerTaskExecutor()) {
            for (int i = 0; i < 12; i++) {
                results.add(executor.submit(() -> submit(admission, key)));
            }
        }
        var first = results.getFirst().get();
        assertThat(first.status()).as(first.body().toString()).isEqualTo(202);
        UUID job = UUID.fromString(first.body().required("job_id").asText());
        for (var result : results) {
            assertThat(result.get().status()).isEqualTo(202);
            assertThat(result.get().body().required("job_id").asText()).isEqualTo(job.toString());
        }
        var conflict = submit(admit("A"), key);
        assertThat(conflict.status()).isEqualTo(409);
        assertThat(conflict.body().path("code").asText()).isEqualTo("IDEMPOTENCY_CONFLICT");
        assertThat(count("SELECT count(*) FROM eval_jobs")).isOne();
        assertThat(count("SELECT count(*) FROM idempotency_records")).isOne();

        dispatch(job);
        expect(job, "COMPLETED");
        assertThat(count("SELECT count(*) FROM eval_runs WHERE run_id = ?", runId(job))).isOne();
        assertThat(queries(job)).hasSize(1);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isOne();
        assertThatThrownBy(() -> jdbc.update("UPDATE eval_case_checkpoints SET reason_code='overwrite'"))
                .isInstanceOf(DataIntegrityViolationException.class);
        assertThatThrownBy(() -> jdbc.update("DELETE FROM eval_case_checkpoints"))
                .isInstanceOf(DataIntegrityViolationException.class);
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='COMPLETED'")).isOne();
        assertThat(count("SELECT max(seq) - count(*) FROM run_events")).isZero();
        assertThat(home.resolve("jobs")).isEmptyDirectory();
        ENGINE.verify(home, runId(job));
    }

    @Test
    void frozenDigestDriftFailsBeforeOpeningAnExecution() throws Exception {
        var changed = python.resolve("one").put("plan_digest", EVIDENCE);
        UUID job = submit(admit(changed, randomUUID(), null));
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(run(job)).doesNotExist();
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints")).isZero();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
    }

    @Test
    void formalProtocolExcludesOtherRunsAndAnOverlappingCase() throws Exception {
        var plan = python.resolve("scale");
        UUID first = submit(admit(plan, randomUUID(), null));
        submit(admit("one"));
        assertThat(jobs.claim("replica-a", 8).orElseThrow().jobId()).isEqualTo(first);
        assertThat(jobs.claim("replica-b", 8)).isEmpty();
        assertThat(callback(first, "POST", "heartbeat", mapper.createObjectNode().put("phase", "PREPARING")).status())
                .isEqualTo(200);
        assertThat(callback(first, "POST", "heartbeat", mapper.createObjectNode().put("phase", "RUNNING")
                .put("runtime_digest", EVIDENCE).put("model_phase", "warmup")).status()).isEqualTo(200);
        var identity = mapper.createObjectNode().put("case_id", plan.path("case_ids").get(0).asText())
                .put("repetition", 1).put("seed", 17).put("binding_digest", EVIDENCE);
        assertThat(callback(first, "POST", "attempts", identity).body().path("permitted").asBoolean()).isTrue();
        identity.put("case_id", plan.path("case_ids").get(1).asText());
        var overlap = callback(first, "POST", "attempts", identity);
        assertThat(overlap.status()).isEqualTo(429);
        assertThat(overlap.body().required("code").asText()).isEqualTo("CASE_CONCURRENCY_LIMIT");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints")).isOne();
    }

    @Test
    void takeoverFencesGatewayAndCallbacksAndCancellationCannotReleaseABudget() throws Exception {
        seal();
        var plan = python.resolve("model");
        UUID job = submit(admit(plan, randomUUID(), null));
        var first = jobs.claim("owner-one", 1).orElseThrow();
        jobs.bind(first, runId(job));
        assertThat(callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "PREPARING")).status())
                .isEqualTo(200);
        var running = mapper.createObjectNode().put("phase", "RUNNING").put("runtime_digest", EVIDENCE);
        assertThat(callback(job, "POST", "heartbeat", running).status()).isEqualTo(200);
        var identity = mapper.createObjectNode().put("case_id", plan.path("case_ids").get(0).asText())
                .put("repetition", 1).put("seed", 17).put("binding_digest", EVIDENCE);
        var permission = callback(job, "POST", "attempts", identity);
        assertThat(permission.body().path("permitted").asBoolean()).as(permission.body().toString()).isTrue();
        String attempt = permission.body().required("attempt_id").asText();
        var duplicate = callback(job, "POST", "attempts", identity);
        assertThat(duplicate.body().required("permitted").asBoolean()).isFalse();
        assertThat(duplicate.body().required("attempt_id").asText()).isEqualTo(attempt);
        assertThat(duplicate.headers().firstValue("X-Gateway-Token")).isEmpty();
        assertThat(callback(job, "POST", "publish", mapper.createObjectNode()).status()).isEqualTo(409);
        expire(job);
        jobs.sweep();
        var second = jobs.claim("owner-two", 1).orElseThrow();
        assertThat(second.leaseEpoch()).isEqualTo(first.leaseEpoch() + 1);
        assertThat(second.jobId()).isEqualTo(first.jobId());
        var receipt = mapper.createObjectNode().put("status", "UNKNOWN").put("binding_digest", EVIDENCE);
        for (var stale : List.of(callback(job, "POST", "heartbeat", running),
                callback(job, "PUT", "attempts/" + attempt + "/receipt", receipt),
                callback(job, "POST", "publish", mapper.createObjectNode()),
                post(permission.header("X-Gateway-Token"), CHAT, REQUEST))) {
            assertThat(stale.status()).as(stale.body().toString()).isEqualTo(409);
            assertThat(stale.body().required("code").asText()).isEqualTo("STALE_LEASE");
        }
        assertThat(requests).isEmpty();
        assertThat(change(job, "cancel", mapper.createObjectNode()).status()).isBetween(200, 202);
        assertThat(status(job)).isEqualTo("CANCELLED");
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(jobs.claim("owner-three", 1)).isEmpty();
        assertThat(count("SELECT count(*) FROM job_grants WHERE grant_id=?", grant)).isOne();
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isOne();
        assertThat(count("SELECT count(*) FROM eval_runs WHERE verified_at IS NOT NULL")).isZero();
    }

    @Test
    void lostReceiptReconcilesThenPairMountsTheOriginalNondeterministicGraph() throws Exception {
        seal();
        var pair = mapper.createObjectNode().put("group_id", randomUUID().toString());
        pair.putArray("experiment_ids").add("A").add("B");
        UUID source = submit(admit(python.resolve("A"), randomUUID(), pair));
        interrupt(source, "receipt", 1);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='IN_FLIGHT'")).isOne();
        assertThat(queries(source)).hasSize(1);
        var proof = mapper.readTree(home.resolve("lost").toFile());
        expire(source);
        ENGINE.start(home, port);
        dispatch(source);
        expect(source, "COMPLETED");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE receipt_digest=? AND status='VERIFIED'",
                proof.required("receipt_digest").asText())).isOne();
        assertThat(queries(source)).hasSize(5).doesNotHaveDuplicates();
        assertThat(files(run(source), "built")).hasSize(1);
        assertThat(files(run(source), "graph.bin")).hasSize(2);

        pair.put("source_job_id", source.toString());
        UUID protectedArm = submit(admit(python.resolve("B"), randomUUID(), pair));
        dispatch(protectedArm);
        expect(protectedArm, "COMPLETED");
        assertThat(queries(protectedArm)).containsExactlyInAnyOrderElementsOf(queries(source));
        assertThat(files(run(protectedArm), "built")).isEmpty();
        var nativeReceipt = artifact(source).required("ingestion_receipts").get(0);
        var mounted = artifact(protectedArm).required("ingestion_receipts").get(0);
        assertThat(mounted.required("index_artifact_digest")).isEqualTo(nativeReceipt.required("index_artifact_digest"));
        for (var receipt : List.of(nativeReceipt, mounted)) {
            var details = receipt.required("details");
            assertThat(details.required("preparation_mode").asText()).isEqualTo("snapshot_mount");
            assertThat(details.required("source_run_id").asText()).isEqualTo(runId(source));
            assertThat(details.required("source_receipt_digest")).isEqualTo(
                    nativeReceipt.required("details").required("source_receipt_digest"));
            assertThat(details.required("snapshot_key").required("index_build_config_digest"))
                    .isEqualTo(details.required("index_build_config_digest"));
        }
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE grant_id=?", grant)).isEqualTo(2);
        ENGINE.verify(home, runId(source));
    }

    @Test
    void onlyPredeclaredPairsWithMatchingBuildInputsMayMount() throws Exception {
        var pair = mapper.createObjectNode().put("group_id", randomUUID().toString());
        pair.putArray("experiment_ids").add("A").add("drift");
        UUID source = submit(admit(python.resolve("A"), randomUUID(), pair));
        dispatch(source);
        expect(source, "COMPLETED");
        pair.put("source_job_id", source.toString());
        var unauthorized = pair.deepCopy();
        unauthorized.putArray("experiment_ids").add("A").add("B");
        UUID other = admit(python.resolve("B"), randomUUID(), unauthorized);
        var denied = submit(other, randomUUID().toString());
        assertThat(denied.status()).isEqualTo(403);
        assertThat(denied.body().required("code").asText()).isEqualTo("SHARING_NOT_AUTHORIZED");

        UUID changed = submit(admit(python.resolve("drift"), randomUUID(), pair));
        dispatch(changed);
        expect(changed, "NEEDS_REVIEW");
        assertThat(files(run(changed), "built")).isEmpty();
        assertThat(queries(changed)).isEmpty();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(2);
    }

    @ParameterizedTest
    @ValueSource(strings = {"snapshot", "receipt"})
    void changedRecoveryBytesNeverTriggerFreshInference(String target) throws Exception {
        UUID job = submit(admit("A"));
        interrupt(job, "receipt", 1);
        var root = home.resolve("prepared-index-snapshots");
        if (target.equals("snapshot")) {
            var original = files(run(job), "graph.bin").getFirst();
            int altered = 0;
            for (var graph : files(root.resolve("objects"), "graph.bin")) {
                if (Files.mismatch(graph, original) == -1) {
                    Files.writeString(graph, "changed");
                    altered++;
                }
            }
            assertThat(altered).isOne();
        } else {
            UUID attempt = jdbc.queryForObject("SELECT attempt_id FROM eval_case_checkpoints", UUID.class);
            var receipt = home.resolve("managed").resolve(runId(job)).resolve("receipts").resolve(attempt + ".json");
            assertThat(receipt).isRegularFile();
            Files.writeString(receipt, "{}");
        }
        expire(job);
        ENGINE.start(home, port);
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(queries(job)).hasSize(1);
        assertThat(files(run(job), "built")).hasSize(1);
        assertThat(count("SELECT count(*) FROM eval_runs WHERE verified_at IS NOT NULL")).isZero();
    }

    @Test
    void atomicPublicationSurvivesProcessDeathBeforeDatabaseProjection() throws Exception {
        seal();
        UUID job = submit(admit("one"));
        interrupt(job, "artifact", 1);
        assertThat(status(job)).isEqualTo("PUBLISHING");
        assertThat(change(job, "cancel", mapper.createObjectNode()).status()).isEqualTo(409);
        var published = artifact(job);
        var manifest = run(job).resolve("artifact-v2/artifact.json");
        var before = Files.getLastModifiedTime(manifest);
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isZero();
        expire(job);
        ENGINE.start(home, port);
        dispatch(job);
        expect(job, "COMPLETED");
        assertThat(queries(job)).hasSize(1);
        assertThat(Files.getLastModifiedTime(manifest)).isEqualTo(before);
        assertThat(artifact(job)).isEqualTo(published);
        assertThat(count("""
                SELECT count(*) FROM eval_runs WHERE artifact_digest=? AND verified_at IS NOT NULL
                    AND record_state='completed'
                """, published.required("artifact_digest").asText())).isOne();
        var notification = mapper.readTree(home.resolve("lost").toFile());
        var metrics = notification.required("metrics");
        assertThat(metrics.size()).isGreaterThanOrEqualTo(7);
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isEqualTo(metrics.size());
        for (JsonNode metric : metrics) {
            assertThat(count("""
                    SELECT count(*) FROM eval_run_metrics_index
                    WHERE artifact_digest=? AND metric_id=? AND descriptor_digest=? AND status=?
                      AND value IS NOT DISTINCT FROM ?::double precision AND observed_count=? AND total_count=?
                    """, published.required("artifact_digest").asText(), metric.required("metric_id").asText(),
                    metric.required("descriptor_digest").asText(), metric.required("status").asText(),
                    metric.required("value").numberValue(), metric.required("observed_count").intValue(),
                    metric.required("total_count").intValue())).isOne();
        }
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='COMPLETED'")).isOne();
        ENGINE.verify(home, runId(job));
    }

    @ParameterizedTest
    @ValueSource(booleans = {true, false})
    void invalidGrantQuarantinesLostPublicationWithoutANewLease(boolean revoke) throws Exception {
        seal();
        UUID job = submit(admit("one"));
        interrupt(job, "artifact", 1);
        var original = artifact(job);
        if (revoke) {
            jdbc.update("UPDATE job_grants SET revoked_at=now() WHERE grant_id=?", grant);
        } else {
            jdbc.update("UPDATE job_grants SET expires_at=now() WHERE grant_id=?", grant);
        }
        var body = (ObjectNode) mapper.readTree(home.resolve("lost").toFile());
        var stale = callback(job, "PUT", "artifact", body);
        assertThat(stale.status()).as(stale.body().toString()).isEqualTo(403);
        assertThat(stale.body().required("code").asText()).isEqualTo("GRANT_REVOKED");
        assertThat(exchange("GET", JOBS + "/" + job + "/review", null, operator()).status()).isEqualTo(403);
        assertThat(change(job, "publication", mapper.createObjectNode().put("disposition", "RECONCILE")
                .put("artifact_digest", original.required("artifact_digest").asText())).status()).isEqualTo(403);
        jobs.sweep();
        assertThat(jobs.claim("new-owner", 1)).isEmpty();
        assertThat(status(job)).isEqualTo("NEEDS_REVIEW");
        assertThat(count("SELECT lease_epoch FROM eval_jobs")).isOne();
        assertThat(count("SELECT count(*) FROM job_audit WHERE reason_code='GRANT_REVOKED'")).isPositive();
        assertThat(count("SELECT count(*) FROM eval_runs WHERE verified_at IS NOT NULL")).isZero();
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isZero();
        assertThat(artifact(job)).isEqualTo(original);
        assertThat(queries(job)).hasSize(1);
    }

    @ParameterizedTest
    @ValueSource(strings = {"LOCAL_THROTTLE", "CONNECT_FAILED", "UPSTREAM_429", "UPSTREAM_502", "UPSTREAM_503"})
    void oneCheckpointSurvivesEvidenceBackedGatewayRetry(String cause) throws Exception {
        seal();
        boolean throttle = cause.equals("LOCAL_THROTTLE");
        if (cause.startsWith("UPSTREAM_")) {
            int status = Integer.parseInt(cause.substring("UPSTREAM_".length()));
            respondWith(i -> i == 1 ? rejected(status) : success());
        } else if (!throttle) {
            sockets.failures = 1;
        }
        UUID job = submit(admit(throttle ? "throttle" : "model"));
        dispatch(job);
        expect(job, "COMPLETED");
        int total = throttle ? 2 : 1; // First call drains the one-request Redis bucket.
        assertThat(count("SELECT completed FROM eval_jobs")).isEqualTo(total);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isEqualTo(total);
        var ledger = rows();
        assertThat(ledger).hasSize(total + 1);
        var rejected = ledger.get(total - 1);
        var success = ledger.get(total);
        assertThat(rejected).containsEntry("outcome", cause).containsEntry("attempt_no", 1);
        assertThat(success).containsEntry("outcome", "SUCCESS").containsEntry("attempt_no", 2)
                .containsEntry("call_id", rejected.get("call_id"))
                .containsEntry("attempt_id", rejected.get("attempt_id"))
                .containsEntry("checkpoint_id", rejected.get("checkpoint_id"));
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE attempt_id=? AND status='VERIFIED'",
                success.get("attempt_id"))).isOne();
        if (cause.equals("UPSTREAM_429")) {
            var firstTime = ((java.sql.Timestamp) rejected.get("created_at")).toInstant();
            var secondTime = ((java.sql.Timestamp) success.get("created_at")).toInstant();
            assertThat(Duration.between(firstTime, secondTime)).isGreaterThanOrEqualTo(Duration.ofMillis(980));
        }
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='NEEDS_REVIEW'")).isZero();
        assertThat(queries(job)).hasSize(total);
    }

    private static MockResponse rejected(int status) {
        return new MockResponse().setResponseCode(status).setHeader("X-Upstream-Executed", "false")
                .setHeader("Retry-After", status == 429 ? "1" : "0");
    }

    @Test
    void exhaustedRejectionsApplyFailurePolicyWithoutReview() throws Exception {
        respondWith(i -> rejected(503));
        UUID job = submit(admit("model"));
        dispatch(job);
        expect(job, "FAILED");
        assertThat(rows()).extracting("outcome").containsExactly("UPSTREAM_503", "UPSTREAM_503", "UPSTREAM_503");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='FAILED'")).isOne();
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='NEEDS_REVIEW'")).isZero();
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isZero();
    }

    @ParameterizedTest
    @ValueSource(strings = {"ReadTimeout", "ambiguous-502", "Worker-crash"})
    void ambiguousQueryCannotResumeOrReplay(String failure) throws Exception {
        seal();
        boolean crash = failure.equals("Worker-crash");
        respondWith(i -> failure.equals("ReadTimeout") ? success().setBodyDelay(2, TimeUnit.SECONDS)
                : new MockResponse().setResponseCode(502));
        UUID job = submit(admit(crash ? "crash" : "model"));
        dispatch(job);
        expect(job, "NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isOne();
        UUID original = jdbc.queryForObject("SELECT attempt_id FROM eval_case_checkpoints", UUID.class);
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(jobs.claim("owner-two", 1)).isEmpty();
        if (crash) {
            assertThat(files(run(job), "sent")).hasSize(1);
        } else {
            assertThat(resolve(job, original, "NOT_DISPATCHED").status()).isEqualTo(409);
            assertThat(rows()).extracting("outcome").containsExactly("INDETERMINATE");
            assertThat(requests).hasSize(1);
        }
        assertThat(resolve(job, original, "TERMINATE").status()).isBetween(200, 202);
        assertThat(status(job)).isEqualTo("FAILED");
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
        assertThat(count("SELECT count(*) FROM eval_run_metrics_index")).isZero();
    }

    private List<UUID> submitSerialStudy(String experiment) throws Exception {
        var plan = python.resolve(experiment);
        var arms = List.of(randomUUID(), randomUUID(), randomUUID());
        var batch = new ArrayList<UUID>();
        for (int domain = 0; domain < 2; domain++) {
            suite = randomUUID();
            seal();
            for (int document = 0; document < 5; document++) {
                member = randomUUID();
                for (UUID arm : arms) {
                    batch.add(submit(admit(plan, arm, null)));
                }
            }
        }
        assertThat(count("SELECT sum(total) FROM eval_jobs")).isEqualTo(300);
        return batch;
    }

    private UUID assertPausedAt205(UUID job) {
        expect(job, "NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isEqualTo(204);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isOne();
        assertThat(count("SELECT 300 - count(*) FROM eval_case_checkpoints")).isEqualTo(95);
        assertThat(count("SELECT sum(completed) FROM eval_jobs")).isEqualTo(204);
        assertThat(jobs.claim("owner-two", 4)).isEmpty();
        return jdbc.queryForObject("""
                SELECT attempt_id FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                WHERE job_id=? AND status='UNKNOWN'
                """, UUID.class, job);
    }

    @Test
    void serialStudyPausesWhenQuery205ReachesUpstreamButItsResponseTimesOut() throws Exception {
        var batch = submitSerialStudy("scale-model");
        for (UUID job : batch.subList(0, 20)) {
            dispatch(job);
            expect(job, "COMPLETED");
        }
        // Each repetition has one warmup and five measured queries. MockWebServer
        // has received the request body before it delays the sixth response.
        respondWith(i -> i == 6 ? success().setBodyDelay(2, TimeUnit.SECONDS) : success());
        UUID job = batch.get(20);
        dispatch(job);
        UUID attempt = assertPausedAt205(job);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE phase='warmup' AND outcome='SUCCESS'"))
                .isEqualTo(41);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE phase='query' AND outcome='SUCCESS'"))
                .isEqualTo(204);
        assertThat(count("""
                SELECT count(*) FROM llm_usage_ledger WHERE job_id=? AND attempt_id=?
                    AND phase='query' AND attempt_no=1 AND outcome='INDETERMINATE'
                """, job, attempt)).isOne();
        assertThat(change(job, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(resolve(job, attempt, "NOT_DISPATCHED").status()).isEqualTo(409);
        dispatcher.tick();
        assertThat(status(job)).isEqualTo("NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED'")).isEqualTo(9);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger WHERE attempt_id=?", attempt)).isOne();
        assertThat(requests).hasSize(41 + 205);
        assertThat(requests.getLast().getBodySize()).isPositive();
    }

    @Test
    void serialStudyStopsAt205ThenContinuesUnderTheOriginalTwoGrants() throws Exception {
        var batch = submitSerialStudy("scale");
        int builds = 0;
        UUID replaced = null;
        for (UUID job : batch) {
            if (job.equals(batch.get(20))) {
                interrupt(job, "attempt", 5);
                expire(job);
                ENGINE.start(home, port);
                dispatch(job);
                UUID original = assertPausedAt205(job);
                replaced = original;
                assertThat(resolve(job, original, "NOT_DISPATCHED").status()).isBetween(200, 202);
                assertThat(change(job, "resume", mapper.createObjectNode()).status()).isBetween(200, 202);
                assertThat(count("SELECT count(*) FROM job_audit WHERE attempt_id=? AND evidence_digest=?",
                        original, EVIDENCE)).isPositive();
                assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE attempt_id=? AND status='UNKNOWN'",
                        original)).isZero();
            }
            dispatch(job);
            expect(job, "COMPLETED");
            var queries = queries(job);
            assertThat(queries.stream().filter(id -> !id.startsWith("__rag_eval_warmup_"))).hasSize(10);
            assertThat(queries.stream().filter(id -> id.startsWith("__rag_eval_warmup_")).count()).isGreaterThanOrEqualTo(2);
            builds += files(run(job), "built").size();
        }
        assertThat(builds).isEqualTo(60);
        assertThat(replaced).isNotNull();
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE attempt_id=?", replaced)).isZero();
        assertThat(count("SELECT count(*) FROM job_grants")).isEqualTo(2);
        assertThat(count("SELECT count(DISTINCT grant_id) FROM eval_jobs")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM eval_runs WHERE verified_at IS NOT NULL")).isEqualTo(30);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isEqualTo(300);
        assertThat(count("SELECT completed FROM run_events ORDER BY seq DESC LIMIT 1")).isEqualTo(300);
        assertThat(count("SELECT max(seq)-count(*) FROM run_events")).isZero();
    }
}
