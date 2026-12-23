package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.Callable;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class GrantServiceTest extends GovernanceSupport {
    private static final String GRANTS = "/api/v1/grants";
    private static final String REVIEWER = "approver-1";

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
        denied(write("researcher-1", "approver", GRANTS, body, "self"), 403, "SELF_APPROVAL");
        denied(approve(body.deepCopy().put("registration_digest", EVIDENCE), "drift"), 409, "REGISTRATION_DRIFT");
        denied(approve(body.deepCopy().put("expires_at", Instant.EPOCH.toString()), "expired"), 422, "INVALID_EXPIRY");
        denied(approve(body.deepCopy().put("expires_at", "tomorrow"), "invalid"), 422, "INVALID_EXPIRY");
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
