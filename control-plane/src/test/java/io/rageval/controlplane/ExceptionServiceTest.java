package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.dao.DataIntegrityViolationException;

class ExceptionServiceTest extends GovernanceSupport {
    private static final String GRANTS = "/api/v1/grants";
    private static final String OWNER = "researcher-1";
    private static final String REVIEWER = "reviewer";

    private ObjectNode approval(JsonNode registration) {
        return mapper.createObjectNode()
                .put("registration_id", registration.required("registration_id").asText())
                .put("registration_digest", registration.required("registration_digest").asText())
                .put("reason", "Reviewed the frozen scope and justification")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
    }

    private JsonNode approve(ObjectNode body, String key) throws Exception {
        var result = write(REVIEWER, "approver", GRANTS, body, key);
        assertThat(result.status()).as(result.body().toString()).isBetween(200, 201);
        return result.body();
    }

    private void revoke(JsonNode decision) throws Exception {
        String id = decision.required("grant_ids").get(0).asText();
        var result = write(REVIEWER, "approver", GRANTS + "/" + id + "/revoke",
                mapper.createObjectNode().put("reason", "Withdraw original batch"), randomUUID().toString());
        assertThat(result.status()).as(result.body().toString()).isEqualTo(200);
    }

    private Exchange request(JsonNode next, JsonNode original, String reason, String key) throws Exception {
        var body = mapper.createObjectNode().put("exception_reason", reason)
                .put("registration_digest", next.required("registration_digest").asText())
                .put("reference_registration_id", original.required("registration_id").asText());
        String path = "/api/v1/registrations/" + next.required("registration_id").asText() + "/exceptions";
        return write(OWNER, "researcher", path, body, key);
    }

    private String requestDigest(JsonNode next, JsonNode original, String key) throws Exception {
        var response = request(next, original, "Repeat after an interrupted collection", key);
        assertThat(response.status()).as(response.body().toString()).isBetween(200, 201);
        return response.body().required("exception_digest").asText();
    }

    private static void denied(Exchange reply, int status, String code) {
        assertThat(reply.status()).as(reply.body().toString()).isEqualTo(status);
        assertThat(reply.body().required("code").asText()).isEqualTo(code);
    }

    @Test
    void unstartedUsableBatchForeignOwnerAndChangedScopeAreIneligible() throws Exception {
        UUID first = createSuite("papers", 1);
        UUID second = createSuite("finance", 1);
        var original = registerStudy(OWNER, List.of(first, second));
        var next = registerStudy(OWNER, List.of(first, second));
        denied(request(next, original, "Unapproved batch", "pending"), 409, "INVALID_EXCEPTION_REFERENCE");
        var decision = approve(approval(original), "initial");
        denied(request(next, original, "Not started yet", "unstarted"), 409, "INVALID_EXCEPTION_REFERENCE");
        revoke(decision);
        var partial = registerStudy(OWNER, List.of(first));
        denied(request(partial, original, "Drop one domain", "partial"), 409, "INVALID_EXCEPTION_REFERENCE");
        var other = registerStudy("someone-else", List.of(first, second));
        denied(request(other, original, "Change owner", "transfer"), 404, "REGISTRATION_NOT_FOUND");
        denied(request(next, original, " ", "blank"), 422, "INVALID_REQUEST");
        for (String value : List.of("private /Users/fixture/data", "source C:\\private\\source",
                "retry with Bearer fixture-only", "legacy token=private", "key sk-test-only",
                "API key: hidden", "密钥为 123", "失效口令", "文件：/private/tmp/foo", "eyJhbGc.eyJu.xyz",
                "ａｐｉ　ｋｅｙ", "source%2fkey", "path x/y/z", "paste {\"question\":\"hidden\"}")) {
            denied(request(next, original, value, "sensitive"), 422, "PRIVATE_EXCEPTION_REASON");
        }
        denied(write(REVIEWER, "approver", GRANTS, approval(next).put("exception_digest", EVIDENCE), "invented"),
                409, "EXCEPTION_NOT_REQUESTED");
        denied(write(REVIEWER, "approver", GRANTS, approval(next), "ordinary"), 409, "QUOTA_EXHAUSTED");
        assertThat(count("SELECT count(*) FROM exception_requests")).isZero();
        assertThat(count("SELECT count(*) FROM registration_decisions")).isOne();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
    }

    @Test
    void separateApprovalPinsTheRequestAndKeepsBothDomainsExploratoryAfterRevocation() throws Exception {
        var suites = List.of(createSuite("papers", 1), createSuite("finance", 1));
        var original = registerStudy(OWNER, suites);
        revoke(approve(approval(original), "initial"));
        var next = registerStudy(OWNER, suites);
        String pin = requestDigest(next, original, "request");
        assertThat(requestDigest(next, original, "request")).isEqualTo(pin);
        var review = exchange("GET", "/api/v1/registrations/" + next.required("registration_id").asText(),
                null, headers(REVIEWER, "approver"));
        assertThat(review.body().path("exception_reason").textValue()).isEqualTo("Repeat after an interrupted collection");
        denied(request(next, original, "New basis", "changed"), 409, "EXCEPTION_CONFLICT");
        denied(write(REVIEWER, "approver", GRANTS, approval(next), "implicit"), 409, "EXCEPTION_APPROVAL_REQUIRED");
        denied(write(REVIEWER, "approver", GRANTS, approval(next).put("exception_digest", EVIDENCE), "wrong"),
                409, "EXCEPTION_DRIFT");
        var body = approval(next).put("exception_digest", pin);
        denied(write(OWNER, "approver", GRANTS, body, "self"), 403, "SELF_APPROVAL");
        assertThat(count("SELECT count(*) FROM exception_approvals")).isZero();

        var granted = approve(body, "additional");
        assertThat(approve(body, "additional")).isEqualTo(granted);
        assertThat(granted.required("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(granted.required("grant_ids").size()).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM holdout_pools WHERE batch_limit=1 AND arm_limit=1")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM sealed_test_grants WHERE batch_slot=2")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM grant_arms WHERE arm_slot=2")).isEqualTo(6);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE action='exception.approve' AND actor_id=? AND decision='ALLOW'
                    AND reason_code='EXPLORATORY' AND facts_digest=?
                """, REVIEWER, pin)).isOne();
        assertThatThrownBy(() -> jdbc.update("UPDATE exception_requests SET exception_reason='rewrite'"))
                .isInstanceOf(DataIntegrityViolationException.class);
        assertThatThrownBy(() -> jdbc.update("DELETE FROM exception_approvals"))
                .isInstanceOf(DataIntegrityViolationException.class);

        revoke(granted);
        String grant = granted.required("grant_ids").get(0).asText();
        var status = exchange("GET", GRANTS + "/" + grant, null, headers(REVIEWER, "approver"));
        assertThat(status.body().required("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(status.body().hasNonNull("revoked_at")).isTrue();
        var renamed = registerStudy(OWNER, suites);
        denied(request(renamed, next, "Repeat an exception", "chain"), 409, "INVALID_EXCEPTION_REFERENCE");
        denied(write(REVIEWER, "approver", GRANTS, approval(renamed), "ordinary"), 409, "QUOTA_EXHAUSTED");
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(4);
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(12);
    }

    @Test
    void twoProposalsRacingForOneReferenceCannotEachObtainAnOverride() throws Exception {
        var suites = List.of(createSuite("papers", 1), createSuite("finance", 1));
        var original = registerStudy(OWNER, suites);
        revoke(approve(approval(original), "initial"));
        var first = registerStudy(OWNER, suites);
        var second = registerStudy(OWNER, suites.reversed());
        var a = approval(first).put("exception_digest", requestDigest(first, original, "request-a"));
        var b = approval(second).put("exception_digest", requestDigest(second, original, "request-b"));
        var gate = new CyclicBarrier(2);
        try (var executor = Executors.newVirtualThreadPerTaskExecutor()) {
            var attempts = List.of(a, b).stream().map(body -> executor.submit(() -> {
                gate.await(10, TimeUnit.SECONDS);
                return write(REVIEWER, "approver", GRANTS, body, randomUUID().toString());
            })).toList();
            var one = attempts.getFirst().get(20, TimeUnit.SECONDS);
            var two = attempts.getLast().get(20, TimeUnit.SECONDS);
            var winner = one.status() == 409 ? two : one;
            assertThat(winner.status()).as(winner.body().toString()).isBetween(200, 201);
            denied(one.status() == 409 ? one : two, 409, "EXCEPTION_ALREADY_USED");
            assertThat(winner.body().required("grant_ids").size()).isEqualTo(2);
        }
        assertThat(count("SELECT count(*) FROM exception_approvals")).isOne();
        assertThat(count("SELECT count(*) FROM registration_decisions")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM job_grants")).isEqualTo(4);
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(12);
        assertThat(count("SELECT count(*) FROM eval_runs")).isZero();
    }

    @Test
    void preauthorizedSecondBatchIsAlsoAnExploratoryRerun() throws Exception {
        jdbc.update("""
                INSERT INTO holdout_pools(pool_key,policy_digest,batch_limit,arm_limit) VALUES ('papers',?,2,2)
                """, EVIDENCE);
        var suites = List.of(createSuite("papers", 1));
        approve(approval(registerStudy(OWNER, suites)), "first");
        var next = registerStudy("another", suites);
        var repeat = approve(approval(next), "second");
        assertThat(repeat.required("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(count("SELECT count(*) FROM exploratory_registrations WHERE registration_id=?",
                UUID.fromString(next.required("registration_id").asText()))).isOne();
        assertThat(count("SELECT count(*) FROM exception_approvals")).isZero();
    }
}
