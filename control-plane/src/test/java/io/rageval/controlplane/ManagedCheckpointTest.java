package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.ArrayList;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.springframework.dao.DataIntegrityViolationException;

class ManagedCheckpointTest extends ManagedTestSupport {
    private record ModelAttempt(UUID job, String token) {}

    private ModelAttempt modelAttempt() throws Exception {
        var plan = python.resolve("model");
        var job = submit(admit(plan, randomUUID(), null));
        assertThat(jobs.claim("gateway", 1)).isPresent();
        callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "PREPARING"));
        callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "RUNNING")
                .put("runtime_digest", EVIDENCE));
        var permission = callback(job, "POST", "attempts", mapper.createObjectNode()
                .put("case_id", plan.required("case_ids").get(0).asText())
                .put("repetition", 1).put("seed", plan.required("seed").asLong()).put("binding_digest", EVIDENCE));
        return new ModelAttempt(job, permission.header("X-Gateway-Token"));
    }

    @Test
    void aRevocationBetweenGatewayAttemptsBlocksTheNextDispatch() throws Exception {
        seal();
        var attempt = modelAttempt();
        respondWith(i -> {
            jdbc.update("UPDATE job_grants SET revoked_at = now() WHERE grant_id = ?", grant);
            return new MockResponse().setResponseCode(503).setHeader("X-Upstream-Executed", "false");
        });
        var reply = post(attempt.token(), CHAT, REQUEST);
        reply.assertError(403, false);
        assertThat(reply.body().required("code").asText()).isEqualTo("GRANT_REVOKED");
        assertThat(requests).hasSize(1);
        assertThat(rows()).extracting("outcome").containsExactly("UPSTREAM_503");
        assertThat(status(attempt.job())).isEqualTo("NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isOne();
    }

    @Test
    void interruptedGatewayThreadPersistsReviewEvenWithoutAPythonFailureCallback() throws Exception {
        var attempt = modelAttempt();
        respondWith(i -> {
            sockets.caller.interrupt();
            return success().setBodyDelay(2, TimeUnit.SECONDS);
        });
        post(attempt.token(), CHAT, REQUEST).assertError(502, true);
        assertThat(requests).hasSize(1);
        assertThat(status(attempt.job())).isEqualTo("NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='UNKNOWN'")).isOne();
        assertThat(jobs.claim("recovery", 1)).isEmpty();
    }

    @Test
    void throughputCapSurvivesParallelCallbacksAndConflictingProofIsQuarantined() throws Exception {
        seal();
        var plan = python.resolve("A");
        var admission = randomUUID();
        jdbc.update("""
                INSERT INTO job_admissions (admission_id, owner_id, study_id, registration_id, suite_id,
                    member_id, arm_id, grant_id, experiment_id, plan_ref, plan_digest, execution_policy, expected)
                VALUES (?, 'researcher-1', ?, ?, ?, ?, ?, ?, 'A', ?, ?,
                    '{"concurrency":2,"formal_latency":false,"warmup_queries":0}', ?::jsonb)
                """, admission, study, registration, suite, member, randomUUID(), grant,
                plan.required("plan_ref").asText(), plan.required("plan_digest").asText(), plan.toString());
        var job = submit(admission);
        assertThat(jobs.claim("first", 1).orElseThrow().jobId()).isEqualTo(job);
        assertThat(callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "PREPARING")).status())
                .isEqualTo(200);
        assertThat(callback(job, "POST", "heartbeat", mapper.createObjectNode().put("phase", "RUNNING")
                .put("runtime_digest", EVIDENCE)).status()).isEqualTo(200);

        var attempts = new ArrayList<Future<Exchange>>();
        try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
            for (var id : plan.required("case_ids")) {
                attempts.add(pool.submit(() -> callback(job, "POST", "attempts", mapper.createObjectNode()
                        .put("case_id", id.asText()).put("repetition", 1).put("seed", plan.required("seed").asLong())
                        .put("binding_digest", EVIDENCE))));
            }
        }
        int denied = 0;
        String admitted = null;
        for (var task : attempts) {
            Exchange response = task.get();
            if (response.status() == 429) {
                assertThat(response.body().required("code").asText()).isEqualTo("CASE_CONCURRENCY_LIMIT");
                denied++;
            } else {
                assertThat(response.status()).isEqualTo(200);
                admitted = response.body().required("attempt_id").asText();
            }
        }
        assertThat(denied).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status = 'IN_FLIGHT'")).isEqualTo(2);
        String suffix = "attempts/" + admitted + "/receipt";
        var proof = mapper.createObjectNode().put("binding_digest", EVIDENCE).put("status", "VERIFIED")
                .put("receipt_ref", "managed/" + runId(job) + "/receipts/" + admitted + ".json")
                .put("receipt_digest", EVIDENCE);
        var receipts = new ArrayList<Future<Exchange>>();
        try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
            for (int i = 0; i < 8; i++) {
                receipts.add(pool.submit(() -> callback(job, "PUT", suffix, proof.deepCopy())));
            }
        }
        for (var task : receipts) {
            assertThat(task.get().status()).isEqualTo(200);
        }
        assertThat(count("SELECT completed FROM eval_jobs")).isOne();
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='VERIFIED'")).isOne();
        proof.put("receipt_digest", "sha256:" + "0".repeat(64));
        assertThat(callback(job, "PUT", suffix, proof).status()).isEqualTo(409);
        assertThat(status(job)).isEqualTo("NEEDS_REVIEW");
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE receipt_digest = ?", EVIDENCE)).isOne();
        assertThat(count("SELECT count(*) FROM job_audit WHERE decision='DENY' AND reason_code='CHECKPOINT_CONFLICT'"))
                .isOne();
        assertThatThrownBy(() -> jdbc.update("UPDATE job_grants SET expires_at = expires_at + interval '1 hour'"))
                .isInstanceOf(DataIntegrityViolationException.class);
        assertThatThrownBy(() -> jdbc.update("UPDATE eval_jobs SET grant_id = NULL"))
                .isInstanceOf(DataIntegrityViolationException.class);
    }
}
