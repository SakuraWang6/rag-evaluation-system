package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;
import static org.mockito.ArgumentMatchers.anyInt;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.clearInvocations;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;

import com.fasterxml.jackson.databind.node.ObjectNode;
import com.zaxxer.hikari.HikariDataSource;
import java.io.IOException;
import java.net.SocketTimeoutException;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.Callable;
import java.util.concurrent.CancellationException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.transaction.support.TransactionSynchronizationManager;

class GrantServiceTest extends GovernanceSupport {
    private static final String GRANTS = "/api/v1/grants";
    private static final String REVIEWER = "approver-1";
    @Autowired HikariDataSource db;

    private ObjectNode approval(ObjectNode registration) {
        return mapper.createObjectNode().put("registration_id", registration.required("registration_id").asText())
                .put("registration_digest", registration.required("registration_digest").asText())
                .put("reason", "Approved frozen comparison")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
    }

    private Exchange approve(ObjectNode body, String key) throws Exception {
        return write(REVIEWER, "approver", GRANTS, body, key);
    }

    private Exchange reject(ObjectNode registration, String key) throws Exception {
        String path = "/api/v1/registrations/" + registration.required("registration_id").asText() + "/reject";
        var body = mapper.createObjectNode().put("registration_digest", registration.required("registration_digest").asText())
                .put("reason", "Insufficient comparison controls");
        return write("approver-2", "approver", path, body, key);
    }

    private static List<Exchange> race(List<Callable<Exchange>> contenders) throws Exception {
        var gate = new CyclicBarrier(contenders.size());
        var results = new ArrayList<Exchange>();
        try (var pool = Executors.newVirtualThreadPerTaskExecutor()) {
            var tasks = contenders.stream().map(action -> pool.submit(() -> {
                gate.await(10, TimeUnit.SECONDS);
                return action.call();
            })).toList();
            for (var task : tasks) {
                results.add(task.get(20, TimeUnit.SECONDS));
            }
        }
        return results;
    }

    private static void denied(Exchange reply, int status, String code) {
        assertThat(reply.status()).as(reply.body().toString()).isEqualTo(status);
        assertThat(reply.body().required("code").asText()).isEqualTo(code);
    }

    private static void accepted(Exchange reply, String decision, int suites) {
        assertThat(reply.status()).as(reply.body().toString()).isBetween(200, 202);
        assertThat(reply.body().required("decision").asText()).isEqualTo(decision);
        assertThat(reply.body().required("grant_ids").size()).isEqualTo(suites);
    }

    private void assertAllocations(int suites) {
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(suites);
        assertThat(count("SELECT count(*) FROM job_grants")).isEqualTo(suites);
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(suites * 3);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
    }

    private List<ObjectNode> batch(List<String> ids) {
        return ids.stream().map(id -> plans.get(id).deepCopy()).toList();
    }

    private record Transition(String path, String principal, String role, String url, ObjectNode body, int status) {}

    private Transition transition(String operation) throws Exception {
        var catalog = List.of(createSuite("papers", 1));
        if ("suite.create".equals(operation)) {
            var study = previewStudy("owner", catalog);
            return new Transition("/api/v1/studies/" + study.required("study_id").asText(),
                    "curator", "custodian", "/api/v1/suites", suiteBody("finance", 1), 201);
        }
        if ("registration.freeze".equals(operation)) {
            var body = previewStudy("owner", catalog);
            return new Transition("/api/v1/studies/" + body.required("study_id").asText(),
                    "owner", "researcher", "/api/v1/registrations", body, 201);
        }
        var registration = registerStudy("owner", catalog);
        String path = "/api/v1/studies/" + registration.remove("study_id").asText();
        var approval = approval(registration);
        if ("grant.approve".equals(operation)) {
            return new Transition(path, REVIEWER, "approver", GRANTS, approval, 200);
        }
        accepted(approve(approval, "approve"), "APPROVED", 1);
        return new Transition(path, "owner", "researcher", path + "/start", registration, 202);
    }

    private Exchange submit(Transition action, String key) throws Exception {
        return write(action.principal(), action.role(), action.url(), action.body(), key);
    }

    @ParameterizedTest
    @ValueSource(strings = {"suite.create", "registration.freeze", "grant.approve", "study.start"})
    void slowRevalidationAndSameKeyRetriesLeaveProgressAndAuditAvailable(String operation) throws Exception {
        var action = transition(operation);
        int previous = count("SELECT count(*) FROM audit_logs WHERE action=? AND reason_code='OK'", operation);
        String path = action.path();
        var owner = headers("owner", "researcher");
        var inside = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        var leased = new AtomicBoolean();
        clearInvocations(stubPython);
        doAnswer(call -> {
            leased.set(databaseLeased());
            return suites.get(call.getArgument(0, String.class)).deepCopy();
        }).when(stubPython).resolveSuite(anyString(), anyInt(), anyString());
        doAnswer(call -> {
            if (databaseLeased()) {
                leased.set(true);
            }
            inside.countDown();
            assertThat(release.await(12, TimeUnit.SECONDS)).isTrue();
            return batch(call.getArgument(0));
        }).when(stubPython).resolveBatch(anyList(), anyList());

        assertThat(exchange("GET", path, null, owner).status()).isEqualTo(200);
        int pool = db.getMaximumPoolSize();
        var calls = new ArrayList<Future<Exchange>>();
        int peak = 0;
        Exchange progress;
        long latency;
        try (var threads = Executors.newVirtualThreadPerTaskExecutor()) {
            try {
                calls.add(threads.submit(() -> submit(action, "same")));
                assertThat(inside.await(5, TimeUnit.SECONDS)).isTrue();
                var issued = new CountDownLatch(pool - 1);
                for (int i = 1; i < pool; i++) {
                    calls.add(threads.submit(() -> {
                        issued.countDown();
                        return submit(action, "same");
                    }));
                }
                assertThat(issued.await(5, TimeUnit.SECONDS)).isTrue();
                long until = System.nanoTime() + Duration.ofMillis(500).toNanos();
                while (System.nanoTime() < until) {
                    peak = Math.max(peak, db.getHikariPoolMXBean().getActiveConnections());
                    Thread.sleep(10);
                }
                assertThat(calls).noneMatch(Future::isDone);
                long start = System.nanoTime();
                progress = exchange("GET", path, null, owner);
                latency = Duration.ofNanos(System.nanoTime() - start).toMillis();
            } finally {
                release.countDown();
            }
            var first = calls.getFirst().get();
            if (operation.equals("grant.approve")) {
                accepted(first, "APPROVED", 1);
            }
            for (var call : calls) {
                assertThat(call.get().status()).isEqualTo(action.status());
                assertThat(call.get().body()).isEqualTo(first.body());
            }
        }
        assertThat(exchange("GET", path, null, owner).status()).isEqualTo(200);
        int audits = count("SELECT count(*) FROM audit_logs WHERE action='study.progress' AND decision='ALLOW'");
        System.out.printf("Pending %s requests=%d peakConnections=%d progressMs=%d status=%d progressAudits=%d%n",
                operation, pool, peak, latency, progress.status(), audits);
        assertThat(progress.status()).isEqualTo(200);
        assertThat(latency).isLessThan(db.getConnectionTimeout());
        assertThat(peak).isLessThan(pool);
        assertThat(leased.get()).isFalse();
        assertThat(audits).isEqualTo(3);
        var different = action.body().deepCopy().put("changed", true);
        denied(write(action.principal(), action.role(), action.url(), different, "same"), 409, "IDEMPOTENCY_CONFLICT");
        verify(stubPython).resolveSuite(anyString(), anyInt(), anyString());
        verify(stubPython).resolveBatch(anyList(), anyList());
        int suites = operation.equals("suite.create") ? 2 : 1;
        assertThat(count("SELECT count(*) FROM benchmark_suites")).isEqualTo(suites);
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isEqualTo(suites);
        assertThat(count("SELECT count(*) FROM suite_plans")).isEqualTo(suites * 3);
        assertThat(count("SELECT count(*) FROM experiment_registrations"))
                .isEqualTo(operation.equals("suite.create") ? 0 : 1);
        int approvals = operation.equals("grant.approve") || operation.equals("study.start") ? 1 : 0;
        assertThat(count("SELECT count(*) FROM registration_decisions")).isEqualTo(approvals);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(approvals);
        assertThat(count("SELECT count(*) FROM job_grants")).isEqualTo(approvals);
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(approvals * 3);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(operation.equals("study.start") ? 3 : 0);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action=? AND reason_code='OK'", operation))
                .isEqualTo(previous + 1);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action=? AND reason_code='REPLAY'", operation))
                .isEqualTo(pool - 1);
    }

    private boolean databaseLeased() {
        return TransactionSynchronizationManager.isActualTransactionActive()
                || TransactionSynchronizationManager.hasResource(db);
    }

    @Test
    void concurrentSuitePreparationsCannotBindTheSameSourceToDifferentFamilies() throws Exception {
        var first = suiteBody("papers", 1);
        var second = suiteBody("books", 1);
        String source = suites.get("papers").at("/members/0/source_digest").textValue();
        suites.get("books").withObject("/members/0").put("source_digest", source);
        second.required("plans").forEach(ref -> plans.get(ref.required("experiment_id").textValue())
                .put("source_sha256", source));
        var resolved = new CyclicBarrier(2);
        doAnswer(call -> {
            var rows = batch(call.getArgument(0));
            resolved.await(10, TimeUnit.SECONDS);
            return rows;
        }).when(stubPython).resolveBatch(anyList(), anyList());

        var replies = race(List.of(
                () -> write("curator", "custodian", "/api/v1/suites", first, "first"),
                () -> write("curator", "custodian", "/api/v1/suites", second, "second")));
        assertThat(replies).extracting(Exchange::status).containsExactlyInAnyOrder(201, 409);
        denied(replies.stream().filter(r -> r.status() == 409).findFirst().orElseThrow(), 409, "FAMILY_CONFLICT");
        assertThat(count("SELECT count(*) FROM benchmark_suites")).isOne();
        assertThat(count("SELECT count(*) FROM suite_members")).isOne();
        assertThat(count("SELECT count(*) FROM document_families")).isOne();
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isOne();
        assertThat(count("SELECT count(*) FROM suite_plans")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='suite.create'")).isOne();
    }

    @ParameterizedTest
    @ValueSource(strings = {"catalog", "plans"})
    void suiteResolutionFailureDoesNotPublishOrConsumeTheKey(String failure) throws Exception {
        var body = suiteBody("finance", 1);
        var fail = doThrow(new SocketTimeoutException(), new CancellationException(), new IOException());
        if ("catalog".equals(failure)) {
            fail.doAnswer(call -> suites.get("finance").deepCopy())
                    .when(stubPython).resolveSuite(anyString(), anyInt(), anyString());
        } else {
            fail.doAnswer(call -> batch(call.getArgument(0))).when(stubPython).resolveBatch(anyList(), anyList());
        }
        for (int i = 0; i < 3; i++) {
            denied(write("curator", "custodian", "/api/v1/suites", body, "retry"), 503, "ENGINE_UNAVAILABLE");
        }
        assertThat(count("SELECT count(*) FROM benchmark_suites")).isZero();
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isZero();
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='suite.create'")).isZero();
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE action='suite.create' AND decision='DENY'
                    AND reason_code='ENGINE_UNAVAILABLE'
                """)).isEqualTo(3);
        assertThat(write("curator", "custodian", "/api/v1/suites", body, "retry").status()).isEqualTo(201);
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='suite.create'")).isOne();
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isOne();
        assertThat(count("SELECT count(*) FROM suite_plans")).isEqualTo(3);
    }

    @ParameterizedTest
    @ValueSource(strings = {"registration.freeze", "grant.approve", "study.start"})
    void remoteFailuresLeaveTheKeyRetryableAndEachAttemptAudited(String operation) throws Exception {
        var action = transition(operation);
        doThrow(new SocketTimeoutException(), new CancellationException(), new IOException())
                .doAnswer(call -> batch(call.getArgument(0))).when(stubPython).resolveBatch(anyList(), anyList());
        for (int i = 0; i < 3; i++) {
            denied(submit(action, "retry"), 503, "ENGINE_UNAVAILABLE");
            assertAllocations(operation.equals("study.start") ? 1 : 0);
        }
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation=?", operation)).isZero();
        String target = operation.equals("grant.approve") ? action.body().required("registration_id").asText()
                : action.path().substring(action.path().lastIndexOf('/') + 1);
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE action=? AND decision='DENY'
                AND reason_code='ENGINE_UNAVAILABLE' AND resource_id=?
                """, operation, UUID.fromString(target))).isEqualTo(3);
        assertThat(submit(action, "retry").status()).isEqualTo(action.status());
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation=?", operation)).isOne();
        assertThat(count("SELECT count(*) FROM experiment_registrations")).isOne();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(operation.equals("study.start") ? 3 : 0);
        assertThat(count("SELECT count(*) FROM registration_decisions"))
                .isEqualTo(operation.equals("registration.freeze") ? 0 : 1);
    }

    private void withdraw(String change) throws Exception {
        if (change.equals("EXPIRED")) {
            assertThat(jdbc.update("UPDATE job_grants SET expires_at=now()")).isOne();
        } else {
            String id = jdbc.queryForObject("SELECT grant_id FROM job_grants", String.class);
            var reason = mapper.createObjectNode().put("reason", "Withdraw approval");
            assertThat(write(REVIEWER, "approver", GRANTS + "/" + id + "/revoke", reason, "withdraw").status())
                    .isEqualTo(200);
        }
    }

    private void verifyBlockedStart() {
        assertAllocations(1);
        assertThat(count("SELECT count(*) FROM job_admissions")).isZero();
        assertThat(count("SELECT count(*) FROM idempotency_records WHERE operation='study.start'")).isZero();
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE action='study.start' AND decision='DENY'
                    AND reason_code='GRANT_REVOKED' AND registration_id IS NOT NULL
                """)).isOne();
    }

    @ParameterizedTest
    @ValueSource(strings = {"REVOKED", "EXPIRED"})
    void inactiveBatchFailsBeforeAnyRemoteVerificationEvenInAnOutage(String change) throws Exception {
        var action = transition("study.start");
        withdraw(change);
        clearInvocations(stubPython);
        var progress = exchange("GET", action.path(), null, headers("owner", "researcher"));
        assertThat(progress.body().required("approval_status").asText()).isEqualTo(change);
        doThrow(new SocketTimeoutException()).when(stubPython).resolveBatch(anyList(), anyList());
        denied(submit(action, "outage"), 403, "GRANT_REVOKED");
        verifyNoInteractions(stubPython);
        verifyBlockedStart();
        doAnswer(call -> batch(call.getArgument(0))).when(stubPython).resolveBatch(anyList(), anyList());
        denied(submit(action, "healthy"), 403, "GRANT_REVOKED");
        verifyNoInteractions(stubPython);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.start' AND reason_code='GRANT_REVOKED'"))
                .isEqualTo(2);
        assertAllocations(1);
    }

    @ParameterizedTest
    @ValueSource(strings = {"REVOKED", "EXPIRED"})
    void finalLaunchTransactionRechecksGrantsChangedDuringVerification(String change) throws Exception {
        var action = transition("study.start");
        doAnswer(call -> {
            withdraw(change);
            return batch(call.getArgument(0));
        }).when(stubPython).resolveBatch(anyList(), anyList());
        denied(submit(action, "start"), 403, "GRANT_REVOKED");
        verifyBlockedStart();
    }

    @Test
    void cancellationCommittedDuringVerificationPreventsAnotherLaunch() throws Exception {
        var action = transition("study.start");
        assertThat(submit(action, "first").status()).isEqualTo(202);
        doAnswer(call -> {
            var body = mapper.createObjectNode().put("reason", "Cancel launched study");
            var cancelled = write("owner", "researcher", action.path() + "/cancel", body, "cancel");
            assertThat(cancelled.status()).isEqualTo(200);
            return batch(call.getArgument(0));
        }).when(stubPython).resolveBatch(anyList(), anyList());
        denied(submit(action, "second"), 409, "STUDY_CANCELLED");
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='CANCELLED'")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.start' AND reason_code='STUDY_CANCELLED'"))
                .isOne();
    }

    @Test
    void approvalCannotOverrideRejectionCommittedDuringRemoteChecks() throws Exception {
        var registration = registerStudy("owner", List.of(createSuite("papers", 1)));
        doAnswer(call -> {
            accepted(reject(registration, "reject"), "REJECTED", 0);
            return batch(call.getArgument(0));
        }).when(stubPython).resolveBatch(anyList(), anyList());
        denied(approve(approval(registration), "approve"), 409, "DECISION_CONFLICT");
        assertAllocations(0);
        assertThat(count("SELECT count(*) FROM registration_decisions WHERE decision='REJECTED'")).isOne();
    }

    @Test
    void expiryIsRecheckedAfterTheRemoteCall() throws Exception {
        var body = approval(registerStudy("owner", List.of(createSuite("papers", 1))));
        var expiry = Instant.now().plusSeconds(1);
        doAnswer(call -> {
            await().atMost(Duration.ofSeconds(5)).until(() -> Instant.now().isAfter(expiry));
            return batch(call.getArgument(0));
        }).when(stubPython).resolveBatch(anyList(), anyList());
        clearInvocations(stubPython);
        denied(approve(body.put("expires_at", expiry.toString()), "approve"), 422, "INVALID_EXPIRY");
        verify(stubPython).resolveBatch(anyList(), anyList());
        assertAllocations(0);
        assertThat(count("SELECT count(*) FROM registration_decisions")).isZero();
    }

    @Test
    @ExtendWith(OutputCaptureExtension.class)
    void failedAuditRollsBackApprovalAndEmitsOnlyACorrelationSignal(CapturedOutput output) throws Exception {
        var body = approval(registerStudy("owner", List.of(createSuite("papers", 1))));
        jdbc.execute("ALTER TABLE audit_logs ADD CONSTRAINT fail_audit CHECK (action <> 'grant.approve')");
        try {
            var result = approve(body, "sensitive-key");
            denied(result, 503, "POLICY_STORE_UNAVAILABLE");
            assertThat(result.body().has("grant_ids")).isFalse();
            String trace = result.body().required("trace_id").asText();
            assertThat(output.getAll()).contains(
                    "GOVERNANCE_AUDIT_WRITE_FAILED action=grant.approve trace_id=" + trace + " reason=POLICY_STORE_ERROR")
                    .doesNotContain("sensitive-key", body.required("reason").asText(), body.required("registration_id").asText());
            assertThat(count("SELECT count(*) FROM registration_decisions")).isZero();
            assertAllocations(0);
        } finally {
            jdbc.execute("ALTER TABLE audit_logs DROP CONSTRAINT fail_audit");
        }
        accepted(approve(body, "sensitive-key"), "APPROVED", 1);
    }

    @Test
    void concurrentReplaysReturnExactlyTheOriginalTwoGrants() throws Exception {
        var suites = List.of(createSuite("papers", 1), createSuite("finance", 1));
        var body = approval(registerStudy("researcher-1", suites));
        String key = randomUUID().toString();
        var attempts = new ArrayList<Callable<Exchange>>();
        for (int i = 0; i < 8; i++) {
            attempts.add(() -> approve(body.deepCopy(), key));
        }
        var replies = race(attempts);
        for (var reply : replies) {
            accepted(reply, "APPROVED", 2);
            assertThat(reply.body()).isEqualTo(replies.getFirst().body());
        }
        denied(approve(body.deepCopy().put("reason", "changed"), key), 409, "IDEMPOTENCY_CONFLICT");
        denied(approve(body, randomUUID().toString()), 409, "DECISION_CONFLICT");
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertAllocations(2);
        assertThat(count("SELECT count(*) FROM sealed_test_grants WHERE batch_slot = 1")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM grant_arms WHERE arm_slot = 1")).isEqualTo(6);
    }

    @Test
    void competingStudiesCanRequestTheSamePoolsInOppositeOrder() throws Exception {
        UUID papers = createSuite("papers", 1);
        UUID finance = createSuite("finance", 1);
        var first = approval(registerStudy("researcher-1", List.of(papers, finance)));
        var second = approval(registerStudy("researcher-2", List.of(finance, papers)));
        var replies = race(List.of(() -> approve(first, "first"), () -> approve(second, "second")));
        int winner = replies.getFirst().status() == 409 ? 1 : 0;
        accepted(replies.get(winner), "APPROVED", 2);
        denied(replies.get(1 - winner), 409, "QUOTA_EXHAUSTED");
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertThat(count("SELECT count(DISTINCT registration_id) FROM sealed_test_grants")).isOne();
        assertThat(count("SELECT count(*) FROM sealed_test_grants WHERE registration_id=?",
                UUID.fromString(replies.get(winner).body().required("registration_id").asText()))).isEqualTo(2);
        assertAllocations(2);
    }

    @Test
    void exhaustionInLastPoolRollsBackEarlierPoolAndDecision() throws Exception {
        var suites = List.of(createSuite("papers", 1), createSuite("finance", 1));
        var both = approval(registerStudy("researcher-1", suites));
        var ordered = jdbc.queryForList("""
                SELECT suite_id FROM registration_suites WHERE registration_id=? ORDER BY pool_id
                """, UUID.class, UUID.fromString(both.required("registration_id").asText()));
        var last = approval(registerStudy("researcher-2", List.of(ordered.getLast())));
        accepted(approve(last, "last"), "APPROVED", 1);
        denied(approve(both, "both"), 409, "QUOTA_EXHAUSTED");
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE decision='DENY' AND reason_code='QUOTA_EXHAUSTED'"))
                .isOne();
        assertThat(count("SELECT count(*) FROM sealed_test_grants WHERE suite_id=?", ordered.getFirst())).isZero();
        assertAllocations(1);
        var remaining = approval(registerStudy("researcher-3", List.of(ordered.getFirst())));
        accepted(approve(remaining, "remaining"), "APPROVED", 1);
        assertAllocations(2);
    }

    @Test
    void configurationQuotaIsIndependentOfRemainingBatchCapacity() throws Exception {
        jdbc.update("""
                INSERT INTO holdout_pools (pool_key, policy_digest, batch_limit, arm_limit)
                VALUES ('finance', ?, 2, 1)
                """, EVIDENCE);
        var suites = List.of(createSuite("finance", 1));
        var first = approval(registerStudy("researcher-1", suites));
        var second = approval(registerStudy("researcher-2", suites));
        accepted(approve(first, "first"), "APPROVED", 1);
        denied(approve(second, "second"), 409, "QUOTA_EXHAUSTED");
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertThat(count("""
                SELECT p.batch_limit - count(*) FROM holdout_pools p JOIN sealed_test_grants USING (pool_id)
                WHERE p.pool_key = 'finance' GROUP BY p.batch_limit
                """)).isOne();
        assertAllocations(1);
    }

    @Test
    void concurrentApprovalAndRejectionCommitOnlyOneDecision() throws Exception {
        var registration = registerStudy("researcher-1", List.of(createSuite("finance", 1)));
        var body = approval(registration);
        var replies = race(List.of(() -> approve(body, "approve"), () -> reject(registration, "reject")));
        boolean approved = replies.getFirst().status() != 409;
        var winner = approved ? replies.getFirst() : replies.getLast();
        accepted(winner, approved ? "APPROVED" : "REJECTED", approved ? 1 : 0);
        denied(approved ? replies.getLast() : replies.getFirst(), 409, "DECISION_CONFLICT");
        var replay = approved ? approve(body, "approve") : reject(registration, "reject");
        assertThat(replay.body()).isEqualTo(winner.body());
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertAllocations(approved ? 1 : 0);
    }

    @ParameterizedTest
    @ValueSource(booleans = {true, false})
    void eachDecisionIsFinalAndReplayable(boolean approveFirst) throws Exception {
        var registration = registerStudy("researcher-1", List.of(createSuite("papers", 1)));
        var body = approval(registration);
        var first = approveFirst ? approve(body, "approve") : reject(registration, "reject");
        accepted(first, approveFirst ? "APPROVED" : "REJECTED", approveFirst ? 1 : 0);
        var other = approveFirst ? reject(registration, "reject") : approve(body, "approve");
        denied(other, 409, "DECISION_CONFLICT");
        var replay = approveFirst ? approve(body, "approve") : reject(registration, "reject");
        assertThat(replay.body()).isEqualTo(first.body());
        assertAllocations(approveFirst ? 1 : 0);
    }

    @Test
    void selfApprovalDriftAndInvalidExpiryDoNotDecideOrReserve() throws Exception {
        var body = approval(registerStudy("researcher-1", List.of(createSuite("finance", 1))));
        clearInvocations(stubPython);
        denied(write("researcher-1", "researcher", GRANTS, body, "role"), 403, "ROLE_FORBIDDEN");
        denied(write("researcher-1", "approver", GRANTS, body, "self"), 403, "SELF_APPROVAL");
        denied(approve(body.deepCopy().put("registration_digest", EVIDENCE), "drift"), 409, "REGISTRATION_DRIFT");
        denied(approve(body.deepCopy().put("expires_at", Instant.EPOCH.toString()), "expired"), 422, "INVALID_EXPIRY");
        denied(approve(body.deepCopy().put("expires_at", "tomorrow"), "invalid"), 422, "INVALID_EXPIRY");
        verifyNoInteractions(stubPython);
        assertThat(count("SELECT count(*) FROM registration_decisions")).isZero();
        assertAllocations(0);
        accepted(approve(body, "valid"), "APPROVED", 1);
    }

    @Test
    void revocationAndItsReplayNeverReleaseTheBatchOrConfigurationSlots() throws Exception {
        var suites = List.of(createSuite("papers", 1), createSuite("finance", 1));
        var body = approval(registerStudy("researcher-1", suites));
        var first = approve(body, "first");
        accepted(first, "APPROVED", 2);
        String id = first.body().required("grant_ids").get(0).asText();
        String path = GRANTS + "/" + id + "/revoke";
        var reason = mapper.createObjectNode().put("reason", "Withdraw approval");
        var revoked = write(REVIEWER, "approver", path, reason, "withdraw");
        assertThat(revoked.status()).as(revoked.body().toString()).isEqualTo(200);
        assertThat(revoked.body().required("grant_id").asText()).isEqualTo(id);
        assertThat(Instant.parse(revoked.body().required("revoked_at").asText())).isNotNull();
        assertThat(write(REVIEWER, "approver", path, reason, "withdraw").body()).isEqualTo(revoked.body());
        assertThat(approve(body, "first").body()).isEqualTo(first.body());
        assertThat(count("SELECT count(*) FROM job_grants WHERE revoked_at IS NOT NULL")).isOne();
        var other = approval(registerStudy("researcher-2", suites));
        denied(approve(other, "resubmit"), 409, "QUOTA_EXHAUSTED");
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertAllocations(2);
    }
}
