package io.rageval.controlplane.security;

import static java.nio.charset.StandardCharsets.UTF_8;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.GatewayTestSupport;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.config.GatewayProperties;
import io.rageval.controlplane.ledger.UsageLedger;
import java.math.BigDecimal;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.dao.IncorrectUpdateSemanticsDataAccessException;
import org.springframework.transaction.support.TransactionTemplate;

class PermitLedgerIntegrationTest extends GatewayTestSupport {
    @Autowired UsageLedger ledger;
    @Autowired GatewayProperties gateway;

    private ModelCall call(ExecutionPermit permit) {
        return new ModelCall(UUID.randomUUID(), "tr_1234", permit, gateway.resolve("mock", "test-chat", CHAT),
                CHAT, mapper.createObjectNode());
    }

    @ParameterizedTest
    @ValueSource(strings = {"iss", "aud"})
    void signatureAloneCannotAuthorizeAnotherService(String field,
            @Value("${gateway.hmac-secret}") String testSecret) throws Exception {
        var token = activate(queryPermit());
        var payload = Base64.getUrlDecoder().decode(token.substring(0, token.indexOf('.')));
        var claims = (ObjectNode) mapper.readTree(payload);
        claims.put(field, "another-service");
        var encoder = Base64.getUrlEncoder().withoutPadding();
        String encoded = encoder.encodeToString(mapper.writeValueAsBytes(claims));
        var mac = Mac.getInstance("HmacSHA256");
        mac.init(new SecretKeySpec(testSecret.getBytes(UTF_8), "HmacSHA256"));
        String otherService = encoded + "." + encoder.encodeToString(mac.doFinal(encoded.getBytes(UTF_8)));

        assertThat(post(otherService, CHAT, REQUEST).status()).isEqualTo(401);
        assertThat(requests).isEmpty();
        assertThat(jdbc.queryForMap("SELECT * FROM gateway_permit_audit"))
                .containsEntry("decision", "DENY").containsEntry("registration_id", null);
    }

    @Test
    void unverifiableCostCeilingBlocksAdmissionEvenWithProviderQuotas() throws Exception {
        var permit = queryPermit();
        assertThatThrownBy(() -> permits.activate(permit, BigDecimal.TEN))
                .isInstanceOfSatisfying(GatewayException.class, error -> {
                    assertThat(error.status()).isEqualTo(409);
                    assertThat(error.code()).isEqualTo("COST_LIMIT_UNVERIFIABLE");
                });
        assertThat(jdbc.queryForObject("""
                SELECT reason_code FROM gateway_permit_audit WHERE decision = 'DENY' AND job_id = ?
                """, String.class, permit.jobId())).isEqualTo("COST_LIMIT_UNVERIFIABLE");
        assertThat(post(tokens.issue(permit), CHAT, REQUEST).status()).isEqualTo(403);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
    }

    @ParameterizedTest
    @CsvSource({
        "other/test-chat@r1, MODEL_NOT_ALLOWED",
        "mock/test-chat-extra@r1, MODEL_NOT_ALLOWED",
        "mock/test-chat@different-revision, MODEL_FORBIDDEN"
    })
    void configuredProviderModelAndRevisionMustMatchThePermit(String allowed, String reason) throws Exception {
        var p = queryPermit();
        var permit = new ExecutionPermit(p.purpose(), p.registrationId(), p.jobId(), p.runId(),
                p.checkpointId(), p.caseId(), p.attemptId(), p.reviewDigest(), p.planDigest(), p.leaseEpoch(),
                p.phase(), p.studyMode(), p.protocol(), Set.of(allowed),
                p.authScope(), p.cachePolicy(), p.expiresAt());
        var reply = post(activate(permit), CHAT, REQUEST, Map.of("X-Provider", "mock"));

        assertThat(reply.status()).isEqualTo(403);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
        assertThat(jdbc.queryForObject("""
                SELECT reason_code FROM gateway_permit_audit
                WHERE decision = 'DENY' AND job_id = ? AND trace_id = ?
                """, String.class, permit.jobId(), reply.body().required("trace_id").asText()))
                .isEqualTo(reason);
    }

    @ParameterizedTest
    @ValueSource(strings = {"ingestion", "warmup"})
    void preparationIsMeteredAgainstItsJobWithoutInventingACase(String phase) throws Exception {
        var permit = jobWithoutCheckpoint(phase);
        var reply = post(activate(permit), CHAT, REQUEST);

        assertThat(reply.status()).isEqualTo(200);
        assertThat(rows()).singleElement().satisfies(row -> assertThat(row)
                .containsEntry("phase", phase)
                .containsEntry("registration_id", permit.registrationId())
                .containsEntry("job_id", permit.jobId())
                .containsEntry("run_id", permit.runId())
                .containsEntry("case_id", null)
                .containsEntry("checkpoint_id", null));
    }

    @Test
    void queryCannotBorrowAPreparationPermitWithoutACheckpoint() throws Exception {
        var permit = jobWithoutCheckpoint("query");
        var reply = post(activate(permit), CHAT, REQUEST);

        assertThat(reply.status()).isEqualTo(403);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
        assertThat(jdbc.queryForObject("""
                SELECT reason_code FROM gateway_permit_audit
                WHERE decision = 'DENY' AND job_id = ? AND trace_id = ?
                """, String.class, permit.jobId(), reply.body().required("trace_id").asText()))
                .isEqualTo("INVALID_SCOPE");
    }

    @Test
    void reviewIsBoundToApprovedInputAndRouteWithoutReusingAJobLease() throws Exception {
        var review = reviewPermit("REVIEW_CALL");
        String token = activate(review);

        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(200);
        assertThat(post(token, CHAT, REQUEST.replace("private-prompt", "changed")).status()).isEqualTo(403);
        assertThat(post(token, EMBEDDINGS, REQUEST).status()).isEqualTo(403);
        assertThat(post(tokens.issue(reviewPermit("MODEL_CALL")), CHAT, REQUEST)
                .body().required("code").asText()).isEqualTo("WRONG_PURPOSE");
        permits.revokeReview(review.registrationId(), review.reviewDigest());
        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(403);

        assertThat(requests).hasSize(1);
        assertThat(rows()).singleElement().satisfies(row -> assertThat(row)
                .containsEntry("phase", "review")
                .containsEntry("registration_id", review.registrationId())
                .containsEntry("review_digest", review.reviewDigest())
                .containsEntry("job_id", null)
                .containsEntry("run_id", null)
                .containsEntry("checkpoint_id", null));
    }

    @Test
    void unfinishedDispatchSurvivesCallerRollbackAndCannotBeReplaced(
            @Autowired TransactionTemplate transactions) {
        var permit = queryPermit();
        var call = call(permit);
        var callId = call.callId();
        transactions.executeWithoutResult(status -> {
            ledger.begin(call, 1);
            status.setRollbackOnly();
        });

        assertThat(rows()).singleElement().satisfies(row -> assertThat(row)
                .containsEntry("outcome", "INDETERMINATE")
                .containsEntry("finished_at", null)
                .containsEntry("attempt_id", permit.attemptId()));
        assertThatThrownBy(() -> ledger.begin(call, 1))
                .isInstanceOf(DuplicateKeyException.class);
        ledger.finish(callId, 1, "INDETERMINATE", 200L, null, null, false);
        assertThatThrownBy(() -> ledger.finish(callId, 1, "SUCCESS", 1L, 1L, 1L, false))
                .isInstanceOf(IncorrectUpdateSemanticsDataAccessException.class);
        assertThat(rows().getFirst()).containsEntry("outcome", "INDETERMINATE");
    }

    @ParameterizedTest
    @ValueSource(strings = {"attempt_no = 0", "latency_ms = -1", "input_tokens = -1",
            "output_tokens = -1", "phase = 'other'", "job_id = NULL", "checkpoint_id = NULL",
            "attempt_id = NULL", "phase = 'review'", "route = '/elsewhere'", "repetition = 0",
            "repetition = 1, warmup_index = 1"})
    void postgresRejectsInconsistentUsage(String assignment) {
        ledger.begin(call(queryPermit()), 1);
        assertThatThrownBy(() -> jdbc.update("UPDATE llm_usage_ledger SET " + assignment))
                .isInstanceOf(DataIntegrityViolationException.class);
    }

    private static ExecutionPermit jobWithoutCheckpoint(String phase) {
        var source = queryPermit();
        return new ExecutionPermit("MODEL_CALL", source.registrationId(), source.jobId(), source.runId(),
                null, null, null, null, source.planDigest(), source.leaseEpoch(), phase, source.studyMode(),
                source.protocol(), source.allowedModels(), source.authScope(), source.cachePolicy(), source.expiresAt());
    }

    private static ExecutionPermit reviewPermit(String purpose) throws Exception {
        var source = queryPermit();
        byte[] request = (CHAT + "\n" + REQUEST).getBytes(UTF_8);
        String digest = "sha256:" + HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(request));
        return new ExecutionPermit(purpose, source.registrationId(), null, null, null, null, null,
                digest, null, 0, "review", source.studyMode(), source.protocol(), source.allowedModels(),
                source.authScope(), source.cachePolicy(), source.expiresAt());
    }
}
