package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import io.rageval.controlplane.api.GatewayException;
import java.net.InetSocketAddress;
import java.net.URI;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;

class PlanBatchTransportTest {
    private final ObjectMapper mapper = new ObjectMapper();

    @Test
    void verifiesTheCompleteOrderedResponseOfEachSignedChunk() throws Exception {
        var tokens = new ServiceTokens("test-only-plan-" + "a".repeat(32), mapper);
        var server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        var pins = List.of("a".repeat(64), "b".repeat(64));
        var sizes = new CopyOnWriteArrayList<Integer>();
        server.createContext("/internal/v1/plans/resolve-batch", exchange -> {
            try (exchange) {
                var body = exchange.getRequestBody().readAllBytes();
                var bearer = exchange.getRequestHeaders().getFirst("Authorization");
                var encoded = bearer.substring("Bearer ".length(), bearer.indexOf('.'));
                var claims = mapper.readTree(Base64.getUrlDecoder().decode(encoded));
                if (!"POST".equals(exchange.getRequestMethod())
                        || !mapper.valueToTree(pins).equals(mapper.readTree(body).path("manifest_digests"))
                        || !"resolve-batch".equals(claims.path("purpose").textValue())
                        || !ServiceTokens.digest(body).equals(claims.path("body_digest").textValue())
                        || !ServiceTokens.digest(body).equals(claims.path("plan_digest").textValue())) {
                    exchange.sendResponseHeaders(403, -1);
                    return;
                }
                var ids = mapper.readTree(body).required("experiment_ids");
                sizes.add(ids.size());
                var response = mapper.createObjectNode();
                var plans = response.putArray("plans");
                ids.forEach(id -> plans.addObject().set("experiment_id", id));
                switch (ids.get(0).textValue()) {
                    case "too_large" -> {
                        exchange.sendResponseHeaders(413, -1);
                        return;
                    }
                    case "short" -> plans.remove(1);
                    case "duplicate" -> plans.set(1, plans.get(0));
                    case "reordered" -> plans.add(plans.remove(0));
                    case "invalid" -> plans.set(1, mapper.nullNode());
                    default -> { }
                }
                byte[] payload = mapper.writeValueAsBytes(response);
                exchange.sendResponseHeaders(200, payload.length);
                exchange.getResponseBody().write(payload);
            }
        });
        server.start();
        try {
            var client = new PythonClient(URI.create("http://127.0.0.1:" + server.getAddress().getPort()), mapper, tokens);
            var ids = IntStream.rangeClosed(0, 2048).mapToObj(i -> "id-" + i).toList();
            var delivered = new ArrayList<String>();
            client.resolveEach(ids, pins, (index, item) -> {
                assertThat(index).isEqualTo(delivered.size());
                delivered.add(item.required("experiment_id").textValue());
            });
            assertThat(delivered).isEqualTo(ids);
            assertThat(sizes).containsExactly(2048, 1);
            for (var invalid : List.of("short", "duplicate", "reordered", "invalid")) {
                assertThatThrownBy(() -> client.resolveEach(List.of(invalid, "other"), pins,
                        (index, item) -> delivered.add("unexpected")))
                        .isInstanceOfSatisfying(GatewayException.class, ex -> assertThat(ex.status()).isEqualTo(409))
                        .hasMessage("PLAN_DRIFT");
            }
            assertThat(delivered).isEqualTo(ids);
            assertThatThrownBy(() -> client.resolveBatch(List.of("too_large"), pins))
                    .isInstanceOfSatisfying(GatewayException.class, ex -> assertThat(ex.status()).isEqualTo(422))
                    .hasMessage("REPORT_CAPACITY_EXCEEDED");
            for (var invalid : List.of(ids, List.of("x", "x"), List.of("bad id"), List.<String>of())) {
                assertThatThrownBy(() -> client.resolveBatch(invalid, pins)).hasMessage("INVALID_PLAN_REFERENCE");
            }
            for (var invalid : List.of(List.of("a"), List.of(pins.getFirst(), pins.getFirst()), List.<String>of())) {
                assertThatThrownBy(() -> client.resolveBatch(List.of("x"), invalid)).hasMessage("INVALID_SUITE");
            }
            var duplicate = new ArrayList<>(ids);
            duplicate.set(2048, ids.getFirst());
            assertThatThrownBy(() -> client.resolveEach(duplicate, pins, (index, item) -> {}))
                    .hasMessage("INVALID_PLAN_REFERENCE");
            assertThat(sizes).containsExactly(2048, 1, 2, 2, 2, 2, 1);
        } finally {
            server.stop(0);
        }
    }

    @Test
    void boundsCanonicalManifestBeforeRegistration() {
        int max = 128 * 1024 * 1024;
        ReportCapacity.checkManifestSize(max - 1);
        ReportCapacity.checkManifestSize(max);
        assertThatThrownBy(() -> ReportCapacity.checkManifestSize(max + 1))
                .isInstanceOfSatisfying(GatewayException.class, ex -> assertThat(ex.status()).isEqualTo(422))
                .hasMessage("REPORT_CAPACITY_EXCEEDED");
    }
}
