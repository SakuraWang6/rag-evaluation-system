package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.clearInvocations;
import static org.mockito.Mockito.verifyNoInteractions;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.BooleanNode;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class OwnerApprovalTest extends GovernanceSupport {
    private static final String API = "/api/v1/";
    private static final String OWNER = "study-owner";
    private static final String REVIEWER = "independent-reviewer";

    private JsonNode check(String path, String state, Instant deadline) throws Exception {
        var owner = headers(OWNER, "researcher");
        var progress = exchange("GET", path, null, owner);
        var preview = exchange("GET", path + "/preview", null, owner);
        for (var reply : List.of(progress, preview)) {
            assertThat(reply.status()).as(reply.body().toString()).isEqualTo(200);
            assertThat(reply.header("Cache-Control")).isEqualTo("no-store");
            var body = reply.body();
            assertThat(body.required("approval_status").asText()).isEqualTo(state);
            assertThat(body.required("can_start")).isEqualTo(BooleanNode.valueOf(deadline != null));
            assertThat(body.has("start_before")).isEqualTo(deadline != null);
            assertThat(body.has("start_conflict")).isFalse();
            if (deadline != null) {
                assertThat(Instant.parse(body.required("start_before").asText())).isEqualTo(deadline);
            }
            assertThat(body.toString()).doesNotContain("registration_id", "grant_id", "internal-note",
                    "decided_by", "decided_at", "revoked_by", "exception_reason", REVIEWER,
                    "member_id", "family_key", "pool_id", "release_id", "case_id", "gold_answer", "question");
        }
        return progress.body();
    }

    @Test
    void theOwnerSeesTheFinalRejectionWithoutAccessToReviewOrAnotherStudy() throws Exception {
        var suite = createSuite("papers", 1);
        var created = write(OWNER, "researcher", API + "studies", studyBody(List.of(suite)), "create");
        assertThat(created.status()).isEqualTo(201);
        String id = created.body().required("study_id").asText();
        String path = API + "studies/" + id;
        assertThat(created.body().required("approval_status").asText()).isEqualTo("UNREGISTERED");
        check(path, "UNREGISTERED", null);
        var pins = mapper.createObjectNode().put("study_id", id)
                .put("preview_digest", created.body().required("preview_digest").asText());
        var registered = write(OWNER, "researcher", API + "registrations", pins, "register");
        assertThat(registered.status()).isEqualTo(201);
        var reg = registered.body();
        String detail = API + "registrations/" + reg.required("registration_id").asText();
        check(path, "PENDING", null);
        var reason = mapper.createObjectNode().put("reason", "internal-note")
                .put("registration_digest", reg.required("registration_digest").asText());
        assertThat(write(REVIEWER, "approver", detail + "/reject", reason, "reject").status()).isEqualTo(200);
        var rejected = check(path, "REJECTED", null);
        assertThat(check(path, "REJECTED", null)).isEqualTo(rejected);
        var reviewer = headers(REVIEWER, "approver");
        var decision = exchange("GET", detail, null, reviewer);
        assertThat(decision.status()).isEqualTo(200);
        assertThat(decision.body().required("decision").asText()).isEqualTo("REJECTED");
        assertThat(decision.body().has("can_start")).isFalse();
        for (String route : List.of(path, path + "/preview")) {
            assertThat(exchange("GET", route, null, Map.of()).status()).isEqualTo(401);
            assertThat(exchange("GET", route, null, reviewer).status()).isEqualTo(403);
            var unrelated = exchange("GET", route, null, headers("other", "researcher"));
            assertThat(unrelated.status()).isEqualTo(404);
            assertThat(unrelated.body().toString()).doesNotContain("REJECTED", "approval_status", "can_start");
        }
        for (String route : List.of(detail, API + "registration-history")) {
            assertThat(exchange("GET", route, null, headers(OWNER, "researcher")).status()).isEqualTo(403);
            assertThat(exchange("GET", route, null, headers("other", "researcher")).status()).isEqualTo(403);
        }
        var start = mapper.createObjectNode().put("registration_id", reg.required("registration_id").asText())
                .put("registration_digest", reg.required("registration_digest").asText());
        assertThat(write(OWNER, "researcher", path + "/start", start, "start").status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
    }

    @ParameterizedTest
    @ValueSource(strings = {"EXPIRED", "REVOKED", "START"})
    void onlyAnIntactLiveBatchBeforeExplicitStartIsEligible(String action) throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 1), createSuite("finance", 1)));
        String path = API + "studies/" + registration.remove("study_id").asText();
        var expires = Instant.now().plusSeconds(3600).truncatedTo(ChronoUnit.SECONDS);
        var request = registration.deepCopy().put("reason", "internal-note").put("expires_at", expires.toString());
        var approved = write(REVIEWER, "approver", API + "grants", request, "approve");
        assertThat(approved.status()).as(approved.body().toString()).isEqualTo(200);
        assertThat(check(path, "APPROVED", expires).required("status").asText()).isEqualTo("PENDING");
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM job_admissions")).isZero();
        var grant = UUID.fromString(approved.body().at("/grant_ids/1").asText());
        if ("START".equals(action)) {
            assertThat(write(OWNER, "researcher", path + "/start", registration, "start").status()).isEqualTo(202);
            assertThat(check(path, "APPROVED", null).required("status").asText()).isEqualTo("QUEUED");
            var reason = mapper.createObjectNode().put("reason", "internal-note");
            assertThat(write(OWNER, "researcher", path + "/cancel", reason, "cancel").status()).isEqualTo(200);
            assertThat(check(path, "APPROVED", null).required("status").asText()).isEqualTo("STOPPED");
            return;
        }
        if ("EXPIRED".equals(action)) {
            var sooner = expires.minusSeconds(1800);
            jdbc.update("UPDATE job_grants SET expires_at=?::timestamptz WHERE grant_id=?", sooner.toString(), grant);
            check(path, "APPROVED", sooner);
            jdbc.update("UPDATE job_grants SET expires_at=now() WHERE grant_id=?", grant);
        } else {
            var reason = mapper.createObjectNode().put("reason", "internal-note");
            assertThat(write(REVIEWER, "approver", API + "grants/" + grant + "/revoke", reason, "revoke").status())
                    .isEqualTo(200);
        }
        assertThat(check(path, action, null).required("subscription_allowed")).isEqualTo(BooleanNode.FALSE);
        assertThat(write(OWNER, "researcher", path + "/start", registration, "start").status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(2);
    }

    @ParameterizedTest
    @ValueSource(ints = {8_000, 8_001})
    void executionCapacityCountsCasesAcrossAllArmsAndRepetitions(int repeats) throws Exception {
        var catalog = suiteBody("papers", 1);
        for (String arm : List.of("A", "B", "C")) {
            plans.get("papers-1-" + arm).put("repetitions", repeats);
        }
        var suite = write("curator", "custodian", API + "suites", catalog, "publish");
        assertThat(suite.status()).isEqualTo(201);
        var proposal = studyBody(List.of(UUID.fromString(suite.body().required("suite_id").asText())));
        var created = write(OWNER, "researcher", API + "studies", proposal, "propose");
        if (repeats == 8_000) {
            assertThat(created.status()).isEqualTo(201);
            assertThat(created.body().required("queries").longValue()).isEqualTo(120_000);
            assertThat(created.body().required("prepare_upper_bound").longValue()).isEqualTo(24_000);
            String path = API + "studies/" + created.body().required("study_id").asText();
            assertThat(check(path, "UNREGISTERED", null).required("total").longValue()).isEqualTo(120_000);
        } else {
            assertThat(created.status()).isEqualTo(422);
            assertThat(created.body().required("code").asText()).isEqualTo("REPORT_CAPACITY_EXCEEDED");
            assertThat(count("SELECT count(*) FROM eval_studies")).isZero();
        }
        assertThat(count("SELECT count(*) FROM job_admissions")).isZero();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
    }

    @Test
    void aReferenceArmCanUseItsOwnQueryLimitAndARehearsalCanIncludeRefusalOnlyFamilies() throws Exception {
        var catalog = suiteBody("papers", 2);
        for (String arm : List.of("A", "B", "C")) {
            plans.get("papers-1-" + arm).withObject("/primary_scope").put("answerable_cases", 0);
        }
        for (String id : List.of("papers-1-C", "papers-2-C")) {
            plans.get(id).put("retrieval_candidate_k", 25);
        }
        var suite = write("curator", "custodian", API + "suites", catalog, "publish");
        assertThat(suite.status()).isEqualTo(201);
        var proposal = studyBody(List.of(UUID.fromString(suite.body().required("suite_id").asText())));
        proposal.withObject("/execution_policy").put("failure_policy", "unavailable").put("share_index", false);
        var preview = write(OWNER, "researcher", API + "studies", proposal, "propose");
        assertThat(preview.status()).as(preview.body().toString()).isEqualTo(201);
        var result = preview.body();
        assertThat(result.at("/comparison/suites/0/primary_family_count").intValue()).isOne();
        assertThat(result.at("/comparison/suites/0/refusal_only_family_count").intValue()).isOne();
        var pins = mapper.createObjectNode().put("study_id", result.required("study_id").asText())
                .put("preview_digest", result.required("preview_digest").asText());
        var registered = write(OWNER, "researcher", API + "registrations", pins, "register");
        assertThat(registered.status()).isEqualTo(201);
        var registration = mapper.createObjectNode()
                .put("registration_id", registered.body().required("registration_id").asText())
                .put("registration_digest", registered.body().required("registration_digest").asText());
        var expires = Instant.now().plusSeconds(600).truncatedTo(ChronoUnit.SECONDS);
        var permission = registration.deepCopy().put("reason", "synthetic").put("expires_at", expires.toString());
        assertThat(write(REVIEWER, "approver", API + "grants", permission, "approve").status()).isEqualTo(200);
        clearInvocations(stubPython);
        String path = API + "studies/" + result.required("study_id").asText();
        var progress = check(path, "APPROVED", expires);
        assertThat(check(path, "APPROVED", expires)).isEqualTo(progress);
        verifyNoInteractions(stubPython);
        for (int i = 0; i < 2; i++) {
            assertThat(write(OWNER, "researcher", path + "/start", registration, "start").status()).isEqualTo(202);
        }
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(6);
        assertThat(check(path, "APPROVED", null).required("status").asText()).isEqualTo("QUEUED");
    }
}
