package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import java.io.File;
import java.io.IOException;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.TimeUnit;

/** Starts the real FastAPI engine and CLI against the same disposable controlled store. */
final class ManagedEngine {
    static final String SECRET = "isolated-handoff-secret-" + "x".repeat(32);
    private static final Path ROOT = Path.of("..").toAbsolutePath().normalize();
    private static final Path PLATFORM = ROOT.resolve("platform");
    private static final Path PYTHON = ROOT.resolve(".venv/bin/python");
    private final HttpClient client = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();
    private final int port;
    private Process process;

    ManagedEngine() {
        try (var socket = new ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))) {
            port = socket.getLocalPort();
        } catch (IOException failure) {
            throw new IllegalStateException(failure);
        }
    }

    String url() {
        return "http://127.0.0.1:" + port;
    }

    private ProcessBuilder python(String module, String... args) {
        var command = new ArrayList<>(List.of(Files.exists(PYTHON) ? PYTHON.toString() : "python3", "-m", module));
        command.addAll(List.of(args));
        var builder = new ProcessBuilder(command).redirectErrorStream(true);
        builder.environment().put("PYTHONPATH", PLATFORM + File.pathSeparator + PLATFORM.resolve("src"));
        return builder;
    }

    String cli(Path home, String... args) throws Exception {
        var command = new ArrayList<>(List.of("--home", home.toString()));
        command.addAll(List.of(args));
        return execute(python("rag_eval.cli", command.toArray(String[]::new)));
    }

    void planningInputs(Path inputs, String mode) throws Exception {
        execute(python("tests.rag_eval_platform.planning_inputs", inputs.toString(), mode));
    }

    private String execute(ProcessBuilder builder) throws Exception {
        builder.environment().put("RAG_EVAL_SERVICE_SECRET", SECRET);
        var output = Files.createTempFile("custodian", ".log");
        var task = builder.redirectOutput(output.toFile()).start();
        try {
            assertThat(task.waitFor(60, TimeUnit.SECONDS)).isTrue();
            String value = Files.readString(output);
            assertThat(task.exitValue()).as(value).isZero();
            return value;
        } finally {
            task.destroyForcibly();
            Files.deleteIfExists(output);
        }
    }

    void start(Path home, int controlPort) throws Exception {
        start(home, controlPort, false);
    }

    void start(Path home, int controlPort, boolean production) throws Exception {
        if (process != null && process.isAlive()) {
            return;
        }
        var builder = production
                ? python("rag_eval.cli", "--home", home.toString(), "serve", "--managed-worker", "--port", Integer.toString(port))
                : python("tests.rag_eval_platform.managed_fixture", home.toString(), Integer.toString(port),
                        "http://127.0.0.1:" + controlPort);
        launch(home, controlPort, builder);
    }

    void startReportFixture(Path home, int controlPort, int questions) throws Exception {
        stop();
        launch(home, controlPort, python("tests.rag_eval_platform.report_delivery",
                home.toString(), Integer.toString(port), Integer.toString(questions)));
    }

    private void launch(Path home, int controlPort, ProcessBuilder builder) throws Exception {
        var log = home.resolve("engine.log");
        builder.environment().put("RAG_EVAL_CONTROL_URL", "http://127.0.0.1:" + controlPort);
        builder.environment().put("RAG_EVAL_SERVICE_SECRET", SECRET);
        process = builder.redirectOutput(ProcessBuilder.Redirect.appendTo(log.toFile())).start();
        await().atMost(Duration.ofSeconds(20)).until(() -> {
            if (!process.isAlive()) {
                throw new IllegalStateException(Files.readString(log));
            }
            try {
                return get("/api/v1/product/systems") == 404;
            } catch (IOException notReady) {
                return false;
            }
        });
        assertThat(get("/internal/v1/executions/" + java.util.UUID.randomUUID())).isEqualTo(401);
    }

    private int get(String path) throws Exception {
        var request = HttpRequest.newBuilder(URI.create(url() + path)).timeout(Duration.ofSeconds(2)).build();
        return client.send(request, HttpResponse.BodyHandlers.discarding()).statusCode();
    }

    void verify(Path home, String runId) throws Exception {
        var builder = python("rag_eval.cli", "--home", home.toString(), "verify-run", runId);
        builder.environment().put("RAG_EVAL_SERVICE_SECRET", SECRET);
        var process = builder.start();
        try {
            assertThat(process.waitFor(15, TimeUnit.SECONDS)).isTrue();
            var output = new String(process.getInputStream().readAllBytes(), java.nio.charset.StandardCharsets.UTF_8);
            assertThat(process.exitValue()).as(output).isZero();
            assertThat(output).contains("\"valid\": true");
        } finally {
            process.destroyForcibly();
        }
    }

    void stop() throws Exception {
        if (process != null && process.isAlive()) {
            var children = process.descendants().toList();
            process.destroy();
            if (!process.waitFor(5, TimeUnit.SECONDS)) {
                process.destroyForcibly().waitFor(5, TimeUnit.SECONDS);
            }
            children.stream().filter(ProcessHandle::isAlive).forEach(ProcessHandle::destroyForcibly);
        }
    }
}
