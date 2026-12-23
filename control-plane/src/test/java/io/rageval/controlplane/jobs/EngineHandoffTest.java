package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.ObjectMapper;
import io.rageval.controlplane.api.GatewayException;
import java.net.InetAddress;
import java.net.URI;
import java.util.Base64;
import java.util.UUID;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.MockWebServer;
import okhttp3.mockwebserver.RecordedRequest;
import okhttp3.mockwebserver.SocketPolicy;
import org.junit.jupiter.api.Test;

class EngineHandoffTest {
    private final ObjectMapper mapper = new ObjectMapper();
    private final ServiceTokens tokens = new ServiceTokens("isolated-key-" + "x".repeat(32), mapper);
    private final UUID job = UUID.randomUUID();
    private final String plan = "sha256:" + "e".repeat(64);

    @Test
    void aLostAcceptanceReadsTheDurableRunWithoutIssuingAnotherPut() throws Exception {
        try (var server = new MockWebServer()) {
            server.start(InetAddress.getByName("127.0.0.1"), 0);
            var engine = new PythonClient(URI.create("http://127.0.0.1:" + server.getPort()), mapper, tokens);
            server.enqueue(new MockResponse().setSocketPolicy(SocketPolicy.DISCONNECT_AFTER_REQUEST));
            server.enqueue(new MockResponse().setBody("""
                    {"run_id":"bound","lease_epoch":7}
                    """));
            var lease = new Lease(job, plan, 7, mapper.createObjectNode().put("experiment_id", "protected"), "tr_fedc");
            assertThat(engine.accept(lease)).isEqualTo("bound");
            assertThat(server.getRequestCount()).isEqualTo(2);
            checkRequest(server.takeRequest(), "PUT", "dispatch");
            checkRequest(server.takeRequest(), "GET", "status");
        }
    }

    private void checkRequest(RecordedRequest request, String method, String purpose) throws Exception {
        assertThat(request.getMethod()).isEqualTo(method);
        assertThat(request.getHeader("X-Trace-Id")).isEqualTo("tr_fedc");
        assertThat(request.getPath()).isEqualTo("/internal/v1/executions/" + job);
        String bearer = request.getHeader("Authorization");
        var claims = mapper.readTree(Base64.getUrlDecoder().decode(bearer.substring(7, bearer.indexOf('.'))));
        assertThat(claims.path("purpose").asText()).isEqualTo(purpose);
        assertThat(claims.path("job_id").asText()).isEqualTo(job.toString());
        assertThat(claims.path("lease_epoch").asLong()).isEqualTo(7);
        assertThat(claims.path("body_digest").asText()).isEqualTo(ServiceTokens.digest(request.getBody().readByteArray()));
    }

    @Test
    void callbacksAreBoundToOneAudiencePurposeAndJob() {
        var token = "Bearer " + tokens.issue("heartbeat", job, plan, 7);
        assertThat(tokens.verify(token, "heartbeat", job)).isEqualTo(new ServiceTokens.Scope(job, plan, 7));
        assertThatThrownBy(() -> tokens.verify(token, "artifact", job)).hasMessage("INVALID_SCOPE");
        assertThatThrownBy(() -> tokens.verify(token, "heartbeat", UUID.randomUUID())).hasMessage("INVALID_SCOPE");
        assertThatThrownBy(() -> tokens.verify(token + "z", "heartbeat", job)).hasMessage("INVALID_TOKEN");
        var control = "Bearer " + tokens.issue("stop", job, plan, 7);
        assertThatThrownBy(() -> tokens.verify(control, "heartbeat", job)).hasMessage("INVALID_TOKEN");
        assertThatThrownBy(() -> new ServiceTokens("", mapper).issue("stop", job, plan, 7))
                .isInstanceOf(GatewayException.class).hasMessage("JOB_CREDENTIALS_UNAVAILABLE");
    }
}
