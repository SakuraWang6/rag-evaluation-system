package io.rageval.controlplane.jobs;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.awaitility.Awaitility.await;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;
import io.rageval.controlplane.api.GatewayException;
import java.io.File;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Arrays;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

class ReportTransportTest {
    private static final String SECRET = "test-only-capacity-" + "a".repeat(32);
    private final ObjectMapper mapper = new ObjectMapper();
    private final ServiceTokens tokens = new ServiceTokens(SECRET, mapper);
    @TempDir Path home;

    @Test
    void supportRequiresACompleteContextAndBoundedDecisionMetadata() throws Exception {
        var scope = (ObjectNode) mapper.readTree("""
                {"study_id":"s","registration_id":"reg","report_digest":"d","run_id":"r","case_id":"c","repetition":1}
                """);
        var result = scope.deepCopy().put("version", "managed-report/4").put("arm_code", "A")
                .put("domain", "qasper").put("question", "duration").put("answer", "42 ms")
                .put("evidence_result", "unlocalized").put("verdict", "correct").putNull("comparison");
        result.putArray("evidence");
        var context = result.putArray("stages").addObject().put("stage", "context")
                .put("observation_status", "observed").put("completeness", "complete").put("item_count", 1);
        context.putArray("positions");
        var support = result.putObject("answer_support").put("verdict", "supported")
                .put("source", "human").put("revision", 2).putNull("unavailable_reason");
        ReportProjection.check(scope, result);
        support.put("note", "private");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        support.remove("note");
        context.put("completeness", "partial");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        context.put("completeness", "complete").put("item_count", 0);
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        context.put("item_count", 1);
        result.put("evidence_result", "no_trace");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        context.put("observation_status", "unobserved").put("completeness", "unknown").putNull("item_count");
        support.put("unavailable_reason", "context_unobserved");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        support.putNull("verdict").putNull("source").put("revision", 0);
        ReportProjection.check(scope, result);
        support.put("unavailable_reason", "context_empty");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        result.put("evidence_result", "execution_failed").put("verdict", "unavailable");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
        support.put("unavailable_reason", "answer_unavailable");
        ReportProjection.check(scope, result);
        support.put("unavailable_reason", "private");
        assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
    }

    static Stream<Arguments> reportSizes() {
        var cases = Stream.of(Arguments.of(5_110, 14, 2_000), Arguments.of(1_789, 10, 50_000));
        // Opt in to both ceilings together without slowing the regular unit suite.
        if (Boolean.getBoolean("rageval.it.maxReport")) {
            return Stream.concat(cases, Stream.of(
                    Arguments.of(ReportCapacity.MAX_DOCUMENTS / 2, 14, StudyProtocol.MAX_RESAMPLES)));
        }
        return cases;
    }

    @ParameterizedTest
    @MethodSource("reportSizes")
    void realFreezeAndAuthorizedReadKeepBothDomains(int n, int stride, int draws) throws Exception {
        var allowed = new AtomicBoolean(true);
        Set<String> redeemed = ConcurrentHashMap.newKeySet();
        var control = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        control.createContext("/internal/v1/disclosures/authorize", exchange -> {
            byte[] body = exchange.getRequestBody().readAllBytes();
            tokens.verifyDisclosure(exchange.getRequestHeaders().getFirst("Authorization"), body);
            var scope = mapper.readTree(body);
            boolean ok = allowed.get() && redeemed.add(scope.required("request_id").asText());
            exchange.sendResponseHeaders(ok ? 200 : 403, 2);
            try (var out = exchange.getResponseBody()) {
                out.write(new byte[]{'{', '}'});
            }
        });
        control.start();
        try {
            var process = engine(control.getAddress().getPort(), n, stride, draws);
            try {
                await().atMost(Duration.ofSeconds(45)).until(() -> {
                    if (!process.isAlive()) {
                        throw new IllegalStateException(Files.readString(home.resolve("engine.log")));
                    }
                    return Files.exists(home.resolve("port"));
                });
                var endpoint = URI.create("http://127.0.0.1:" + Files.readString(home.resolve("port")));
                var client = new PythonClient(endpoint, mapper, tokens);
                byte[] payload = Files.readAllBytes(home.resolve("request.json"));
                verifyProtocolLimits(payload, n, draws);
                long start = System.nanoTime();
                var version = client.report(true, payload);
                long ms = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - start);
                String study = version.required("study_id").asText();
                String digest = version.required("report_digest").asText();
                var path = home.resolve("managed/reports").resolve(study).resolve(digest.substring(7) + ".json");
                assertThat(ServiceTokens.digest(Files.readAllBytes(path))).isEqualTo(digest);
                var scope = mapper.createObjectNode().put("study_id", study)
                        .put("subject_id", "recipient").put("disclosure_id", randomUUID().toString())
                        .put("request_id", randomUUID().toString()).put("report_digest", digest);
                scope.set("registration_id", version.required("registration_id"));
                byte[] request = mapper.writeValueAsBytes(scope);
                var result = client.report(false, request);
                ReportProjection.check(scope, result);
                int bytes = mapper.writeValueAsBytes(result).length;
                System.out.printf("capacity perDomain=%d resamples=%d freezeMs=%d requestBytes=%d responseBytes=%d%n",
                        n, draws, ms, payload.length, bytes);
                if (n >= 5_110) {
                    assertThat(bytes).isGreaterThan(4 * 1024 * 1024);
                }
                assertThat(result.at("/inference/resamples").intValue()).isEqualTo(draws);
                assertThat(result.at("/inference/effect").asText()).isEqualTo("BOTH_DOMAINS_IMPROVED");
                assertThat(result.required("domains")).hasSize(2);
                for (var domain : result.required("domains")) {
                    assertThat(domain.required("document_results")).hasSize(n);
                    assertThat(domain.required("paired").intValue()).isEqualTo(n);
                    assertThat(domain.at("/inference/lower").doubleValue()).isGreaterThan(0.03);
                }
                denied(client, request);
                scope.put("request_id", randomUUID().toString());
                var retry = client.report(false, mapper.writeValueAsBytes(scope));
                assertThat(retry.equals(result)).isTrue();
                allowed.set(false);
                scope.put("request_id", randomUUID().toString());
                denied(client, mapper.writeValueAsBytes(scope));
                assertThat(redeemed).hasSize(2);
                assertThat(ServiceTokens.digest(Files.readAllBytes(path))).isEqualTo(digest);

                // A well-formed field with an inconsistent denominator must also fail closed.
                var arm = (ObjectNode) result.at("/domains/0/arms/0");
                var support = arm.withObject("/answer_support");
                var coverage = support.withObject("/coverage");
                assertThat(coverage.path("supported_rate").isNull()).isTrue();
                coverage.put("supported_rate", 0.0);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                coverage.putNull("supported_rate").put("judged", 1);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                coverage.put("judged", 0);
                var reasons = coverage.withObject("/unavailable_reasons");
                reasons.put("private_note", 0);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                reasons.remove("private_note");
                ReportProjection.check(scope, result);
                // Even two internally consistent histograms cannot count absent
                // generation traces as eligible for support review.
                var original = arm.deepCopy();
                long planned = arm.get("answerable").longValue();
                arm.put("evidence_observation_rate", 0.0).putNull("evidence_complete_rate")
                        .put("evidence_complete", 0).put("evidence_partial", 0).put("evidence_missing", 0)
                        .put("evidence_observed", 0).put("evidence_unavailable", planned);
                var missing = arm.putObject("evidence_unavailable_reasons").put("no_trace", planned);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                reasons.put("context_unobserved", planned);
                coverage.put("eligible", arm.get("queries").longValue() - planned);
                ReportProjection.check(scope, result);
                missing.remove("no_trace");
                missing.put("execution_failed", planned);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                reasons.remove("context_unobserved");
                reasons.put("answer_unavailable", planned);
                arm.put("unavailable", planned).put("failed", planned);
                ReportProjection.check(scope, result);

                // Add one failed refusal. None of the answerable trials have
                // traces, so the failure cannot explain away a supported vote.
                missing.remove("execution_failed");
                missing.put("no_trace", planned);
                arm.put("queries", planned + 1).put("unanswerable", 1).put("unavailable", 1).put("failed", 1);
                reasons.put("answer_unavailable", 1).put("context_unobserved", planned - 1);
                support.withObject("/counts").put("supported", 1).put("not_reviewed", planned);
                coverage.put("eligible", 1).put("judged", 1).put("supported_rate", 1.0);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                reasons.put("context_unobserved", planned);
                support.withObject("/counts").put("supported", 0).put("not_reviewed", planned + 1);
                coverage.put("eligible", 0).put("judged", 0).putNull("supported_rate");
                ReportProjection.check(scope, result);
                arm.setAll(original);
                arm.put("evidence_observation_rate", 0.5);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
                arm.put("evidence_observation_rate", 1.0);
                arm.withObject("/evidence_unavailable_reasons").put("private_note", 0);
                assertThatThrownBy(() -> ReportProjection.check(scope, result)).hasMessage("ARTIFACT_INVALID");
            } finally {
                process.destroy();
                if (!process.waitFor(5, TimeUnit.SECONDS)) {
                    process.destroyForcibly().waitFor();
                }
            }
        } finally {
            control.stop(0);
        }
    }

    private void verifyProtocolLimits(byte[] payload, int documentsPerDomain, int draws) throws Exception {
        var limits = mapper.readTree(home.resolve("limits.json").toFile());
        assertThat(limits.required("documents").intValue()).isEqualTo(ReportCapacity.MAX_DOCUMENTS);
        assertThat(limits.required("resamples").intValue()).isEqualTo(StudyProtocol.MAX_RESAMPLES);
        assertThat(ReportCapacity.MAX_DOCUMENTS % 2).isZero();
        var analysis = mapper.readTree(payload).required("analysis");
        var inference = (ObjectNode) analysis.required("inference");
        assertThat(inference.required("resamples").intValue()).isEqualTo(draws);
        assertThat(inference.required("domains")).hasSize(2);
        if (documentsPerDomain * 2 == ReportCapacity.MAX_DOCUMENTS) {
            assertThat(draws).isEqualTo(StudyProtocol.MAX_RESAMPLES);
        }
        inference.put("resamples", StudyProtocol.MAX_RESAMPLES);
        StudyProtocol.frozen(analysis);
        inference.put("resamples", StudyProtocol.MAX_RESAMPLES + 1);
        assertThatThrownBy(() -> StudyProtocol.frozen(analysis)).hasMessage("INVALID_INFERENCE_PLAN");
    }

    private Process engine(int port, int n, int stride, int draws) throws Exception {
        var root = Path.of("..").toAbsolutePath().normalize();
        var platform = root.resolve("platform");
        var local = root.resolve(".venv/bin/python");
        var builder = new ProcessBuilder(Files.exists(local) ? local.toString() : "python3",
                "-m", "tests.rag_eval_platform.report_capacity", home.toString(), "" + n, "" + stride, "" + draws);
        builder.environment().put("PYTHONPATH", platform + File.pathSeparator + platform.resolve("src"));
        builder.environment().put("RAG_EVAL_CONTROL_URL", "http://127.0.0.1:" + port);
        builder.environment().put("RAG_EVAL_SERVICE_SECRET", SECRET);
        return builder.redirectErrorStream(true).redirectOutput(home.resolve("engine.log").toFile()).start();
    }

    private void denied(PythonClient client, byte[] request) {
        assertThatThrownBy(() -> client.report(false, request)).isInstanceOf(GatewayException.class)
                .hasMessage("DISCLOSURE_FORBIDDEN");
    }

    @Test
    void capDocumentsAcrossSuitesBeforeAllocatingQuotas() {
        var manifest = mapper.createObjectNode();
        manifest.putObject("arms").put("A", "baseline").put("B", "candidate");
        var plans = manifest.putArray("plans");
        var entry = mapper.createObjectNode();
        entry.putObject("expected").put("experiment_id", "synthetic").put("repetitions", 1)
                .putArray("case_ids").add("first");
        for (int i = 0; i < ReportCapacity.MAX_DOCUMENTS; i++) {
            plans.add(entry).add(entry);
        }
        ReportCapacity.check(manifest);
        plans.add(entry).add(entry);
        assertThatThrownBy(() -> ReportCapacity.check(manifest)).hasMessage("REPORT_CAPACITY_EXCEEDED");
    }

    @Test
    void boundedResponseHandlesBothLengthDelimitedAndChunkedBodies() throws Exception {
        var server = HttpServer.create(new InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 0);
        server.createContext("/internal/v1/", exchange -> {
            int length = mapper.readTree(exchange.getRequestBody()).required("length").asInt();
            exchange.sendResponseHeaders(200, length > 0 ? length : 0);
            byte[] padding = new byte[32 * 1024];
            Arrays.fill(padding, (byte) ' ');
            try (var out = exchange.getResponseBody()) {
                out.write(new byte[]{'{', '}'});
                for (int left = Math.abs(length) - 2; left > 0; left -= padding.length) {
                    out.write(padding, 0, Math.min(left, padding.length));
                }
            }
        });
        server.start();
        try {
            var client = new PythonClient(URI.create("http://127.0.0.1:" + server.getAddress().getPort()), mapper, tokens);
            int old = 4 * 1024 * 1024;
            int max = ReportCapacity.MAX_SUMMARY_BYTES;
            for (int length : new int[]{old - 1, old, old + 1, max}) {
                assertThat(client.report(false, size(length)).size()).isZero();
            }
            for (int length : new int[]{max + 1, -(max + 1)}) {
                assertThatThrownBy(() -> client.report(false, size(length))).hasMessage("ENGINE_RESPONSE_TOO_LARGE");
            }
            assertThatThrownBy(() -> client.report(true, size(old + 1))).hasMessage("ENGINE_RESPONSE_TOO_LARGE");
        } finally {
            server.stop(0);
        }
    }

    private byte[] size(int length) throws Exception {
        return mapper.writeValueAsBytes(mapper.createObjectNode().put("length", length));
    }
}
