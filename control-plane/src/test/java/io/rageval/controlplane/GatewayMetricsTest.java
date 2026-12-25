package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.util.Map;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.test.context.TestPropertySource;

@TestPropertySource(properties = {"management.prometheus.metrics.export.enabled=true",
        "jobs.metrics-secret=" + GatewayMetricsTest.SCRAPER})
@ExtendWith(OutputCaptureExtension.class)
class GatewayMetricsTest extends GatewayTestSupport {
    static final String SCRAPER = "scrape-only-synthetic-integration-credential";
    @LocalServerPort int port;

    private HttpResponse<String> scrape(String token) throws Exception {
        var request = HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/actuator/prometheus"));
        if (token != null) {
            request.header("Authorization", "Bearer " + token);
        }
        return HttpClient.newHttpClient().send(request.build(), HttpResponse.BodyHandlers.ofString());
    }

    @Test
    void sealedLabelsAreBoundedAndOnlyCommittedUsageIsCounted(CapturedOutput output) throws Exception {
        var permit = queryPermit("SEALED", "STANDARD", "DISABLED", "private-sealed-scope");
        var token = activate(permit);
        assertThat(scrape(null).statusCode()).isEqualTo(403);
        assertThat(scrape(token).statusCode()).isEqualTo(403);
        respondWith(i -> i == 1 ? new MockResponse().setResponseCode(429)
                .setHeader("X-Upstream-Executed", "false").setHeader("Retry-After", "1") : success());
        var headers = Map.of("Idempotency-Key", "sensitive-id", "X-Trace-Id", "tr_cafeabcd");
        var reply = post(token, CHAT, REQUEST, headers);
        assertThat(reply.status()).isEqualTo(200);
        post(token, CHAT, REQUEST, headers);
        var breaker = breakers.circuitBreaker("mock:test-chat");
        breaker.transitionToOpenState();
        assertThat(post(token, CHAT, REQUEST).status()).isEqualTo(503);
        assertThat(requests).hasSize(2);

        var response = scrape(SCRAPER);
        assertThat(response.statusCode()).isEqualTo(200);
        String metrics = response.body();
        assertThat(metrics).contains("rag_gateway_calls_total", "rag_gateway_active 0",
                "rag_gateway_latency_seconds", "quantile=\"0.95\"", "quantile=\"0.99\"",
                "rag_gateway_quota_rejections_total{cause=\"UPSTREAM_429\"} 1",
                "rag_gateway_breaker_transitions_total{to=\"OPEN\"} 1", "rag_gateway_breaker_rejections_total 1",
                "rag_gateway_tokens_total{direction=\"input\",route=\"chat\"} 21",
                "rag_gateway_tokens_total{direction=\"output\",route=\"chat\"} 5");
        assertThat(metrics.lines().filter(line -> !line.isEmpty() && !line.startsWith("#")))
                .allMatch(line -> line.startsWith("rag_"));
        assertThat(metrics + output.getAll()).doesNotContain("case-205", "run-173", "private-sealed-scope",
                "sensitive-id", permit.jobId().toString(), permit.registrationId().toString(), "test-chat",
                "private-prompt", "private-answer", KEY, SCRAPER, token);
        assertThat(metrics).doesNotContain("tr_cafeabcd", reply.header("X-Call-Id"));
    }
}
