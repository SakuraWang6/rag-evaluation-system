package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.jobs.DispatchReplica;
import io.rageval.controlplane.jobs.Lease;
import java.net.URI;
import java.time.Duration;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.RecordedRequest;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.context.ApplicationContext;

class DispatchFairnessTest extends ManagedTestSupport {
    @Autowired ApplicationContext application;

    private DispatchReplica replica() {
        return new DispatchReplica(application, URI.create("http://127.0.0.1:" + server.getPort()));
    }

    private JsonNode job(UUID id) throws Exception {
        var response = exchange("GET", JOBS + "/" + id, null, operator());
        assertThat(response.status()).isEqualTo(200);
        return response.body();
    }

    @Test
    void lostHandoffAndStatusYieldTheOnlySlotToTheNextJobAcrossReplicas() throws Exception {
        UUID lost = submit(admit("one"));
        UUID next = submit(admit("A"));
        respondToRequest((index, request) -> {
            if (request.getPath().contains(lost.toString())) {
                return new MockResponse().setResponseCode(503);
            }
            return new MockResponse().setBody("{\"run_id\":\"" + runId(next) + "\"}");
        });

        try (var first = replica(); var restarted = replica()) {
            first.tick();
            await().until(() -> "INTERRUPTED".equals(job(lost).path("status").asText()));
            // Advance past the retry deadline. Fair order must survive a slow restart.
            jdbc.update("UPDATE eval_jobs SET handoff_due_at=clock_timestamp() WHERE job_id=?", lost);
            restarted.tick();
            await().until(() -> requests.stream().filter(r -> "PUT".equals(r.getMethod())).count() == 2);
            assertThat(requests.stream().filter(r -> "PUT".equals(r.getMethod())).map(r -> r.getPath()))
                    .containsExactly("/internal/v1/executions/" + lost, "/internal/v1/executions/" + next);
            assertThat(requests.stream().filter(r -> "GET".equals(r.getMethod())).map(r -> r.getPath()))
                    .containsExactly("/internal/v1/executions/" + lost);
        }
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void expiryBeforeHandoffYieldsTheOnlySlotToTheNextJobAfterRestart(boolean admitted) throws Exception {
        UUID stalled = submit(admit("one"));
        UUID ready = submit(admit("A"));
        var expired = jobs.claim("first", 1).orElseThrow();
        assertThat(expired.jobId()).isEqualTo(stalled);
        if (admitted) {
            var request = mapper.createObjectNode().put("registration_id", registration.toString()).putNull("grant_id");
            assertThat(callback(stalled, "POST", "admit", request).status()).isEqualTo(200);
        }
        expire(stalled);
        var stops = jobs.sweep();
        assertThat(stops).extracting(Lease::jobId).containsExactly(stalled);
        jobs.interrupt(expired, "ENGINE_UNREACHABLE");
        var next = jobs.claim("restarted", 1).orElseThrow();
        assertThat(next.jobId()).isEqualTo(ready);
        assertThat(next.leaseEpoch()).isOne();
        assertThat(job(stalled).required("reason_code").asText()).isEqualTo("LEASE_EXPIRED");
    }

    @Test
    void aPriorRunCannotConfirmANewerHandoffOrBypassItsRetryBudget() throws Exception {
        UUID id = submit(admit("one"));
        var accepted = jobs.claim("initial", 1).orElseThrow();
        jobs.bind(accepted, runId(id));
        expire(id);
        jobs.sweep();
        // The confirmed lease recovers immediately. Each later handoff expires without confirmation.
        for (long epoch = 2; epoch <= 6; epoch++) {
            var recovery = jobs.claim("replica-" + epoch, 1).orElseThrow();
            assertThat(recovery.jobId()).isEqualTo(id);
            assertThat(recovery.leaseEpoch()).isEqualTo(epoch);
            expire(id);
            jobs.sweep();
            jobs.interrupt(recovery, "ENGINE_UNREACHABLE");
            assertThat(jobs.claim("early", 1)).isEmpty();
            assertThat(job(id).required("reason_code").asText())
                    .isEqualTo(epoch == 6 ? "HANDOFF_RETRY_EXHAUSTED" : "LEASE_EXPIRED");
            if (epoch < 6) {
                jdbc.update("UPDATE eval_jobs SET handoff_due_at=clock_timestamp() WHERE job_id=?", id);
            }
        }
        assertThat(change(id, "resume", mapper.createObjectNode()).status()).isEqualTo(200);
        assertThat(jobs.claim("reviewed", 1).orElseThrow().leaseEpoch()).isEqualTo(7);
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void confirmedInterruptionYieldsToReadyJobsButStaysAheadOfLaterArrivals(boolean heartbeat) throws Exception {
        var interrupted = submit(admit("one"));
        var waiting = submit(admit("A"));
        var first = jobs.claim("first", 1).orElseThrow();
        assertThat(first.jobId()).isEqualTo(interrupted);
        jobs.bind(first, runId(interrupted));
        if (heartbeat) {
            var body = mapper.createObjectNode().put("phase", "INTERRUPTED");
            assertThat(callback(interrupted, "POST", "heartbeat", body).status()).isEqualTo(200);
        } else {
            expire(interrupted);
            assertThat(jobs.sweep()).extracting(Lease::jobId).containsExactly(interrupted);
        }

        var later = submit(admit("B"));
        var next = jobs.claim("second", 1).orElseThrow();
        assertThat(next.jobId()).isEqualTo(waiting);
        assertThat(next.leaseEpoch()).isOne();
        assertThat(change(waiting, "cancel", mapper.createObjectNode()).status()).isEqualTo(200);
        var recovery = jobs.claim("third", 1).orElseThrow();
        assertThat(recovery.jobId()).isEqualTo(interrupted);
        assertThat(recovery.leaseEpoch()).isEqualTo(2);
        jobs.bind(recovery, runId(interrupted));
        expire(interrupted);
        jobs.sweep();
        assertThat(jobs.claim("fourth", 1).orElseThrow().jobId()).isEqualTo(later);
    }

    @Test
    void repeatedHandoffFailuresRequireAnExplicitResumeWithANewRetryBudget() throws Exception {
        UUID lost = submit(admit("one"));
        for (int epoch = 1; epoch <= 5; epoch++) {
            var lease = await().atMost(Duration.ofSeconds(12))
                    .until(() -> jobs.claim("replica", 1), Optional::isPresent).orElseThrow();
            assertThat(lease.jobId()).isEqualTo(lost);
            assertThat(lease.leaseEpoch()).isEqualTo(epoch);
            jobs.interrupt(lease, "ENGINE_UNREACHABLE");
            assertThat(jobs.claim("restarted", 1)).isEmpty();
        }
        var paused = job(lost);
        assertThat(paused.path("status").asText()).isEqualTo("INTERRUPTED");
        assertThat(paused.path("reason_code").asText()).isEqualTo("HANDOFF_RETRY_EXHAUSTED");
        assertThat(change(lost, "resume", mapper.createObjectNode()).status()).isEqualTo(200);
        Lease resumed = jobs.claim("operator-resumed", 1).orElseThrow();
        assertThat(resumed.leaseEpoch()).isEqualTo(6);
        jobs.interrupt(resumed, "ENGINE_UNREACHABLE");
        assertThat(job(lost).path("reason_code").asText()).isEqualTo("ENGINE_UNREACHABLE");
        assertThat(change(lost, "cancel", mapper.createObjectNode()).status()).isEqualTo(200);
        assertThat(jobs.claim("late", 1)).isEmpty();
    }

    @Test
    void lostHandoffAfterAnAttemptWasIssuedMustNotReleaseAnotherPermit() throws Exception {
        var plan = python.resolve("model");
        UUID lost = submit(admit(plan, UUID.randomUUID(), null));
        Lease lease = jobs.claim("owner", 1).orElseThrow();
        assertThat(callback(lost, "POST", "heartbeat", mapper.createObjectNode().put("phase", "RUNNING")
                .put("runtime_digest", EVIDENCE)).status()).isEqualTo(200);
        var item = mapper.createObjectNode().put("case_id", plan.path("case_ids").get(0).asText())
                .put("repetition", 1).put("seed", 17).put("binding_digest", EVIDENCE);
        assertThat(callback(lost, "POST", "attempts", item).body().path("permitted").asBoolean()).isTrue();

        jobs.interrupt(lease, "ENGINE_UNREACHABLE");
        assertThat(job(lost).path("status").asText()).isEqualTo("NEEDS_REVIEW");
        assertThat(change(lost, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(callback(lost, "POST", "attempts", item).status()).isEqualTo(409);
        assertThat(jobs.claim("replacement", 1)).isEmpty();
    }

    private JsonNode expireWithIssuedAttempt(UUID id, ObjectNode plan) throws Exception {
        var first = jobs.claim("worker", 1).orElseThrow();
        assertThat(first.jobId()).isEqualTo(id);
        jobs.bind(first, runId(id));
        assertThat(callback(id, "POST", "heartbeat", mapper.createObjectNode().put("phase", "RUNNING"))
                .status()).isEqualTo(200);
        var item = mapper.createObjectNode().put("case_id", plan.required("case_ids").get(0).asText())
                .put("repetition", 1).put("seed", 17).put("binding_digest", EVIDENCE);
        var issued = callback(id, "POST", "attempts", item).body();
        assertThat(issued.required("permitted").asBoolean()).isTrue();
        expire(id);
        jobs.sweep();
        return issued.required("attempt_id");
    }

    @Test
    void expiryDuringAnUnconfirmedRecoveryKeepsTheOriginalAttemptInReview() throws Exception {
        var plan = python.resolve("model");
        var id = submit(admit(plan, UUID.randomUUID(), null));
        var attempt = expireWithIssuedAttempt(id, plan);
        var takeover = jobs.claim("recovery", 1).orElseThrow();
        assertThat(takeover.payload().at("/recovery/0/attempt_id")).isEqualTo(attempt);
        expire(id);
        jobs.sweep();
        var paused = job(id);
        assertThat(paused.required("status").asText()).isEqualTo("NEEDS_REVIEW");
        assertThat(paused.required("reason_code").asText()).isEqualTo("UNKNOWN_ATTEMPT");
        assertThat(change(id, "resume", mapper.createObjectNode()).status()).isEqualTo(409);
        assertThat(jobs.claim("no-replay", 1)).isEmpty();
    }

    @Test
    void reconcilingAnIssuedAttemptOnlyHoldsBackItsOwnRegistration() throws Exception {
        var plan = python.resolve("model");
        var interrupted = submit(admit(plan, UUID.randomUUID(), null));
        var sibling = submit(admit("one"));
        var independent = submit(admitInAnotherStudy("A"));
        var attempt = expireWithIssuedAttempt(interrupted, plan);

        assertThat(jobs.claim("other", 1).orElseThrow().jobId()).isEqualTo(independent);
        assertThat(change(independent, "cancel", mapper.createObjectNode()).status()).isEqualTo(200);
        var recovery = jobs.claim("recovery", 1).orElseThrow();
        assertThat(recovery.jobId()).isEqualTo(interrupted);
        assertThat(recovery.payload().at("/recovery/0/attempt_id")).isEqualTo(attempt);
        assertThat(job(sibling).required("status").asText()).isEqualTo("QUEUED");
    }

    private UUID cancelBoundRun(ObjectNode plan) throws Exception {
        UUID id = submit(admit(plan, UUID.randomUUID(), null));
        var lease = jobs.claim("owner", 1).orElseThrow();
        assertThat(lease.jobId()).isEqualTo(id);
        jobs.bind(lease, runId(id));
        assertThat(change(id, "cancel", mapper.createObjectNode()).status()).isEqualTo(200);
        return id;
    }

    @Test
    void staleRunMarkerCannotAuthorizeAStopForAnActiveJob() throws Exception {
        UUID id = submit(admit("one"));
        var lease = jobs.claim("active", 1).orElseThrow();
        jobs.bind(lease, runId(id));
        // Fault injection: a stale Run alone must never stand in for a terminal Job.
        jdbc.update("UPDATE eval_runs SET stop_due_at='infinity', stop_failures=5 WHERE job_id=?", id);
        assertThat(job(id).has("stop_review_version")).isFalse();
        var decision = mapper.createObjectNode().put("stop_review_version", 1);
        var denied = change(id, "retry-stop", decision);
        assertThat(denied.status()).isEqualTo(409);
        assertThat(denied.body().path("code").asText()).isEqualTo("STOP_REVIEW_REQUIRED");
        assertThat(jobs.active(lease)).isTrue();
    }

    private UUID queueThirtyThirdStop(ObjectNode plan) throws Exception {
        for (int i = 0; i < 32; i++) {
            cancelBoundRun(plan);
        }
        return cancelBoundRun(plan);
    }

    @Test
    void failingFirstPageCannotStarveTheNextStopOnRestart() throws Exception {
        var next = queueThirtyThirdStop(python.resolve("one"));
        String path = "/internal/v1/executions/" + next + "/stop";
        respondToRequest((index, request) -> new MockResponse()
                .setResponseCode(path.equals(request.getPath()) ? 200 : 503));

        try (var first = replica(); var restarted = replica()) {
            first.tick();
            await().until(() -> requests.size() == 32);
            assertThat(requests).extracting(r -> r.getPath()).doesNotContain(path);
            restarted.tick();
            await().until(() -> requests.stream().anyMatch(r -> path.equals(r.getPath())));
            assertThat(requests).extracting(r -> r.getPath()).containsOnlyOnce(path);
        }
        assertThat(job(next).path("status").asText()).isEqualTo("CANCELLED");
    }

    @Test
    void slowStopsShareOneBoundAcrossTicksAndLeaveFreeWorkForAnotherReplica() throws Exception {
        var plan = python.resolve("one");
        String next = "/internal/v1/executions/" + queueThirtyThirdStop(plan) + "/stop";
        String last = "/internal/v1/executions/" + cancelBoundRun(plan) + "/stop";
        try (var first = replica(); var second = replica(); var engine = new SlowStops(next)) {
            respondToRequest(engine::respond);
            first.tick();
            await().until(() -> engine.active.get() == 32);
            var ordinary = submit(admit(plan, UUID.randomUUID(), null));
            long start = System.nanoTime();
            first.tick();
            long handoffMs = Duration.ofNanos(engine.handoff.get(3, TimeUnit.SECONDS) - start).toMillis();
            assertThat(job(ordinary).path("status").asText()).isEqualTo("PREPARING");
            // Exercise both the periodic scan and the scan on lease completion.
            var following = submit(admit(plan, UUID.randomUUID(), null));
            var finished = mapper.createObjectNode().put("phase", "CANCELLED");
            assertThat(callback(ordinary, "POST", "heartbeat", finished).status()).isEqualTo(200);
            await().atMost(Duration.ofSeconds(3)).until(() -> {
                first.tick();
                return requests.stream().anyMatch(r -> r.getPath().equals("/internal/v1/executions/" + following));
            });
            assertThat(engine.peak.get()).isEqualTo(32);
            assertThat(engine.nextStarted).isNotDone();

            long free = System.nanoTime();
            engine.releaseOne.complete(null);
            await().pollInterval(Duration.ofMillis(25)).atMost(Duration.ofSeconds(3)).until(() -> {
                CompletableFuture.allOf(CompletableFuture.runAsync(first::tick),
                        CompletableFuture.runAsync(first::tick)).join();
                return engine.nextStarted.isDone();
            });
            long nextMs = Duration.ofNanos(engine.nextStarted.join() - free).toMillis();
            assertThat(engine.peak.get()).isEqualTo(32);
            assertThat(requests).extracting(RecordedRequest::getPath).doesNotContain(last);
            System.out.printf("Terminal stops peak=%d handoffMs=%d nextStopAfterReleaseMs=%d%n",
                    engine.peak.get(), handoffMs, nextMs);
            second.tick();
            await().until(() -> requests.stream().anyMatch(r -> last.equals(r.getPath())));
            assertThat(requests).extracting(RecordedRequest::getPath).containsOnlyOnce(next, last);
        }
    }

    private static final class SlowStops implements AutoCloseable {
        private final String next;
        private final AtomicInteger active = new AtomicInteger();
        private final AtomicInteger peak = new AtomicInteger();
        private final CompletableFuture<Void> releaseOne = new CompletableFuture<>();
        private final CompletableFuture<Void> releaseRest = new CompletableFuture<>();
        private final CompletableFuture<Long> nextStarted = new CompletableFuture<>();
        private final CompletableFuture<Long> handoff = new CompletableFuture<>();

        SlowStops(String next) {
            this.next = next;
        }

        MockResponse respond(int index, RecordedRequest request) {
            String path = request.getPath();
            if ("PUT".equals(request.getMethod())) {
                handoff.complete(System.nanoTime());
                String id = path.substring(path.lastIndexOf('/') + 1).replace("-", "");
                return new MockResponse().setBody("{\"run_id\":\"" + id + "\"}");
            }
            if (request.getBodySize() == 0) {
                // An already fenced handoff can trigger a separate, epoch-only signal.
                return new MockResponse().setResponseCode(204);
            }
            peak.accumulateAndGet(active.incrementAndGet(), Math::max);
            try {
                if (path.equals(next)) {
                    nextStarted.complete(System.nanoTime());
                }
                (index == 1 ? releaseOne : releaseRest).join();
                return new MockResponse().setResponseCode(index <= 32 ? 503 : 204);
            } finally {
                active.decrementAndGet();
            }
        }

        @Override
        public void close() {
            releaseOne.complete(null);
            releaseRest.complete(null);
            await().during(Duration.ofMillis(250)).until(() -> active.get() == 0);
        }
    }

    @Test
    void exhaustedStopDeliveryRequiresAReviewedGenerationAndCannotReactivateTheJob() throws Exception {
        UUID cancelled = cancelBoundRun(python.resolve("one"));
        respondToRequest((index, request) -> new MockResponse().setResponseCode(index <= 5 ? 503 : 200));

        try (var worker = replica()) {
            await().pollInterval(Duration.ofMillis(100)).atMost(Duration.ofSeconds(30)).until(() -> {
                worker.tick();
                return requests.size() >= 5;
            });
            var stopped = await().atMost(Duration.ofSeconds(4))
                    .until(() -> job(cancelled), view -> view.has("stop_review_version"));
            assertThat(stopped.path("reason_code").asText()).isEqualTo("OPERATOR_CANCELLED");
            assertThat(requests).hasSize(5);
            long generation = stopped.required("stop_review_version").longValue();
            var decision = mapper.createObjectNode().put("stop_review_version", generation - 1);
            assertThat(change(cancelled, "retry-stop", decision).status()).isEqualTo(409);
            decision.put("stop_review_version", generation);
            assertThat(change(cancelled, "retry-stop", decision).status()).isEqualTo(200);
            assertThat(change(cancelled, "retry-stop", decision).status()).isEqualTo(409);
            worker.tick();
            await().until(() -> requests.size() == 6);
            assertThat(requests).allSatisfy(request -> {
                assertThat(request.getMethod()).isEqualTo("POST");
                assertThat(request.getPath()).isEqualTo("/internal/v1/executions/" + cancelled + "/stop");
            });
        }
        assertThat(job(cancelled).path("status").asText()).isEqualTo("CANCELLED");
        assertThat(jobs.claim("late", 1)).isEmpty();
    }

    @Test
    void successfulHandoffStartsAFreshBudgetForLaterLeaseRecovery() throws Exception {
        var id = submit(admit("one"));
        for (int epoch = 1; epoch <= 4; epoch++) {
            var lease = jobs.claim("owner", 1).orElseThrow();
            jobs.interrupt(lease, "ENGINE_UNREACHABLE");
            jdbc.update("UPDATE eval_jobs SET handoff_due_at=clock_timestamp() WHERE job_id=?", id);
        }
        var recovered = jobs.claim("owner", 1).orElseThrow();
        jobs.bind(recovered, runId(id));
        expire(id);
        jobs.sweep();
        var takeover = jobs.claim("replacement", 1).orElseThrow();
        jobs.interrupt(recovered, "STALE");
        assertThat(jobs.active(takeover)).isTrue();
        jobs.interrupt(takeover, "ENGINE_UNREACHABLE");
        assertThat(job(id).path("reason_code").asText()).isEqualTo("ENGINE_UNREACHABLE");
    }

    @Test
    void competingStopLeaseCanOnlyBeReclaimedAfterExpiryAndFencesTheOldAck() throws Exception {
        var id = cancelBoundRun(python.resolve("one"));
        var releaseOld = new CompletableFuture<Void>();
        respondToRequest((index, request) -> {
            if (index == 1) {
                releaseOld.join();
            }
            return new MockResponse().setResponseCode(index == 2 ? 503 : 200);
        });
        try (var original = replica(); var replacement = replica()) {
            original.tick();
            await().until(() -> requests.size() == 1);
            replacement.tick();
            await().during(Duration.ofMillis(250)).until(() -> requests.size() == 1);

            jdbc.update("UPDATE eval_runs SET stop_due_at=now()-interval '1 second' WHERE job_id=?", id);
            replacement.tick();
            await().until(() -> requests.size() == 2);
            releaseOld.complete(null);
            await().until(() -> {
                replacement.tick();
                return requests.size() == 3;
            });
            await().during(Duration.ofMillis(250)).until(() -> requests.size() == 3);
        } finally {
            releaseOld.complete(null);
        }
        assertThat(job(id).path("status").asText()).isEqualTo("CANCELLED");
    }
}
