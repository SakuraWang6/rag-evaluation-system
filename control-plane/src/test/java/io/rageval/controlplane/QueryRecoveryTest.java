package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import io.rageval.controlplane.recovery.QueryRecovery;
import io.rageval.controlplane.recovery.QueryRecovery.ReviewRequired;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.context.ApplicationListener;
import org.springframework.context.ConfigurableApplicationContext;
import org.springframework.context.PayloadApplicationEvent;

class QueryRecoveryTest extends GatewayTestSupport {
    @Autowired QueryRecovery recovery;
    @Autowired ConfigurableApplicationContext context;
    private final List<ReviewRequired> transitions = new CopyOnWriteArrayList<>();
    private final ApplicationListener<PayloadApplicationEvent<?>> scheduler = event -> {
        if (event.getPayload() instanceof ReviewRequired review) {
            transitions.add(review);
        }
    };

    @BeforeEach
    void listen() {
        context.addApplicationListener(scheduler);
    }

    @AfterEach
    void stopListening() {
        context.removeApplicationListener(scheduler);
    }

    @Test
    void ambiguousSendPausesTheAttemptAndHandsOffItsExactIdentity() throws Exception {
        var permit = queryPermit();
        String token = activate(permit);
        respondWith(i -> new MockResponse().setResponseCode(502));
        var reply = post(token, CHAT, REQUEST);
        reply.assertError(502, true);
        post(token, CHAT, REQUEST).assertError(403, false);

        assertThat(transitions).singleElement().satisfies(review -> {
            assertThat(review.jobStatus()).isEqualTo("NEEDS_REVIEW");
            assertThat(review.checkpointStatus()).isEqualTo("UNKNOWN");
            assertThat(review.jobId()).isEqualTo(permit.jobId());
            assertThat(review.attemptId()).isEqualTo(permit.attemptId());
            assertThat(review.checkpointId()).isEqualTo(permit.checkpointId());
            assertThat(review.callId()).isEqualTo(UUID.fromString(reply.header("X-Call-Id")));
        });
        assertThat(requests).hasSize(1);
    }

    @Test
    void notificationFailureCannotMaskAnAmbiguousSend() throws Exception {
        ApplicationListener<PayloadApplicationEvent<?>> unavailable = event -> {
            if (event.getPayload() instanceof ReviewRequired) {
                throw new IllegalStateException("listener offline");
            }
        };
        context.addApplicationListener(unavailable);
        try {
            String token = activate(queryPermit());
            respondWith(i -> new MockResponse().setResponseCode(502));
            post(token, CHAT, REQUEST).assertError(502, true);
            post(token, CHAT, REQUEST).assertError(403, false);
            assertThat(requests).hasSize(1);
            assertThat(rows()).extracting("outcome").containsExactly("INDETERMINATE");
        } finally {
            context.removeApplicationListener(unavailable);
        }
    }

    @Test
    void workerCrashAfterInferenceWithoutReceiptBlocksReplayEvenIfTheProviderSucceeded() throws Exception {
        var permit = queryPermit();
        String token = activate(permit);
        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(200);
        // The model answered but Python died before persisting a validated case result.
        recovery.workerLost(permit, false);
        post(token, CHAT, REQUEST).assertError(403, false);
        assertThat(transitions).singleElement().satisfies(review -> {
            assertThat(review.jobStatus()).isEqualTo("NEEDS_REVIEW");
            assertThat(review.checkpointStatus()).isEqualTo("UNKNOWN");
            assertThat(review.attemptId()).isEqualTo(permit.attemptId());
        });
        assertThat(requests).hasSize(1);
        assertThat(rows()).extracting("outcome").containsExactly("SUCCESS");
    }

    @Test
    void neitherAPersistedReceiptNorProvenNonExecutionRequestsReview() throws Exception {
        var permit = queryPermit();
        String token = activate(permit);
        respondWith(i -> new MockResponse().setResponseCode(503).addHeader("X-Upstream-Executed", "false"));
        post(token, CHAT, REQUEST).assertError(503, false);
        assertThat(rows()).extracting("outcome").containsExactly("UPSTREAM_503", "UPSTREAM_503", "UPSTREAM_503");
        recovery.workerLost(permit, true);
        assertThat(transitions).isEmpty();
        assertThat(tokens.authenticate("Bearer " + token)).isEqualTo(permit);
    }
}
