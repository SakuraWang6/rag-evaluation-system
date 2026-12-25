package io.rageval.controlplane.api;

import static java.nio.charset.StandardCharsets.UTF_8;

import io.micrometer.prometheusmetrics.PrometheusMeterRegistry;
import jakarta.servlet.http.HttpServletRequest;
import java.security.MessageDigest;
import java.util.Collections;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.actuate.autoconfigure.metrics.export.ConditionalOnEnabledMetricsExport;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

/** Do not expose Actuator's unguarded Prometheus endpoint. Scrapes have a separate credential. */
@RestController
@ConditionalOnEnabledMetricsExport("prometheus")
class MetricsController {
    private final PrometheusMeterRegistry registry;
    private final byte[] expected;

    MetricsController(PrometheusMeterRegistry registry, @Value("${jobs.metrics-secret:}") String secret) {
        this.registry = registry;
        expected = secret.isBlank() || secret.getBytes(UTF_8).length < 32
                ? null : ("Bearer " + secret).getBytes(UTF_8);
    }

    @GetMapping(value = "/actuator/prometheus", produces = "text/plain;version=0.0.4;charset=utf-8")
    String scrape(HttpServletRequest request) {
        var headers = Collections.list(request.getHeaders("Authorization"));
        if (expected == null || headers.size() != 1
                || !MessageDigest.isEqual(expected, headers.getFirst().getBytes(UTF_8))) {
            throw new GatewayException(403, "METRICS_FORBIDDEN");
        }
        return registry.scrape();
    }
}
