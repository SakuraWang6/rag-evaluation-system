package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import org.springframework.test.context.DynamicPropertyRegistry;

/** The opt-in native integration test may use a pinned, pre-installed local BGE-M3.
 * Never pull a model, forward credentials or accept an arbitrary upstream URL. */
record NativeEmbedding(String provider, String name, String revision, int port) {
    static NativeEmbedding configured() {
        String rawPort = System.getProperty("rageval.it.ollamaPort");
        String digest = System.getProperty("rageval.it.ollamaDigest");
        if (rawPort == null && digest == null) {
            return new NativeEmbedding("mock", Boolean.getBoolean("rageval.it.embedding1024")
                    ? "test-embed-1024" : "test-embed", "r1", 0);
        }
        int port = Integer.parseInt(rawPort);
        if (port < 1 || port > 65535 || digest == null || !digest.matches("sha256:[0-9a-f]{64}")) {
            throw new IllegalArgumentException("Provide a loopback Ollama port and a full manifest digest");
        }
        return new NativeEmbedding("local-bge", "bge-m3:latest", digest, port);
    }

    boolean local() {
        return port > 0;
    }

    String identity() {
        return provider + "/" + name + "@" + revision;
    }

    private String root() {
        return "http://127.0.0.1:" + port;
    }

    void register(DynamicPropertyRegistry settings, int slot) {
        if (!local()) {
            return;
        }
        settings.add("gateway.providers.local-bge.base-url", () -> root() + "/v1");
        settings.add("gateway.providers.local-bge.api-key", () -> "synthetic-local-embedding-test");
        String prefix = "gateway.models[" + slot + "].";
        settings.add(prefix + "provider", this::provider);
        settings.add(prefix + "model", this::name);
        settings.add(prefix + "revision", this::revision);
        settings.add(prefix + "routes[0]", () -> GatewayTestSupport.EMBEDDINGS);
        settings.add(prefix + "dimensions", () -> 1024);
        settings.add(prefix + "rps", () -> 100);
        settings.add(prefix + "tpm", () -> 600_000);
        settings.add(prefix + "minimum-tokens", () -> 100);
        settings.add(prefix + "concurrency", () -> 8);
    }

    void verifyInstallation(ObjectMapper mapper) throws Exception {
        if (!local()) {
            return;
        }
        var request = HttpRequest.newBuilder(URI.create(root() + "/api/tags"))
                .timeout(Duration.ofSeconds(5)).GET().build();
        try (var client = HttpClient.newBuilder().proxy(HttpClient.Builder.NO_PROXY).build()) {
            var response = client.send(request, HttpResponse.BodyHandlers.ofString());
            assertThat(response.statusCode()).isEqualTo(200);
            for (var model : mapper.readTree(response.body()).required("models")) {
                if (name.equals(model.path("name").asText())) {
                    String observed = model.required("digest").asText();
                    assertThat(observed.startsWith("sha256:") ? observed : "sha256:" + observed)
                            .isEqualTo(revision);
                    return;
                }
            }
            throw new IllegalStateException("Pinned BGE-M3 model is absent");
        }
    }
}
