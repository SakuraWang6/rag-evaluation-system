package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;
import static org.mockito.Mockito.doNothing;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.jobs.DevelopmentPlans;
import io.rageval.controlplane.jobs.JobDispatcher;
import io.rageval.controlplane.jobs.JobService;
import io.rageval.controlplane.jobs.PythonClient;
import io.rageval.controlplane.jobs.ServiceTokens;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.AfterAll;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.io.TempDir;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.web.server.LocalServerPort;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.context.TestPropertySource;

/** Real TCP handoffs on both sides, with a manual clock boundary for job scheduling. */
@TestPropertySource(properties = "jobs.dispatch-enabled=false")
abstract class ManagedTestSupport extends GatewayTestSupport {
    static final ManagedEngine ENGINE = new ManagedEngine();
    static final String PROXY = "integration-only-proxy-" + "z".repeat(32);
    static final String EVIDENCE = "sha256:" + "e".repeat(64);
    static final String JOBS = "/api/v1/jobs";
    @TempDir static Path home;
    @LocalServerPort int port;
    @Autowired PythonClient python;
    @MockitoSpyBean DevelopmentPlans developmentPlans;
    @Autowired JobDispatcher dispatcher;
    @Autowired JobService jobs;
    @Autowired ServiceTokens serviceTokens;

    private static final HttpClient HTTP = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1).build();
    final UUID study = randomUUID();
    final UUID registration = randomUUID();
    UUID suite = randomUUID();
    UUID grant;
    UUID member = randomUUID();

    @DynamicPropertySource
    static void managedSettings(DynamicPropertyRegistry settings) {
        settings.add("jobs.python-url", ENGINE::url);
        settings.add("jobs.hmac-secret", () -> ManagedEngine.SECRET);
        settings.add("jobs.proxy-secret", () -> PROXY);
        settings.add("jobs.max-active", () -> 1);
        settings.add("jobs.poll-ms", () -> 30);
    }

    @BeforeEach
    void setupJobs() throws Exception {
        jdbc.execute("""
                TRUNCATE job_grants, job_admissions, idempotency_records, study_event_cursors, job_audit CASCADE
                """);
        for (String name : List.of("lost", "lose-receipt", "lose-attempt", "lose-artifact")) {
            Files.deleteIfExists(home.resolve(name));
        }
        setupEngine();
    }

    void setupEngine() throws Exception {
        ENGINE.start(home, port);
    }

    @AfterAll
    static void shutdownEngine() throws Exception {
        ENGINE.stop();
    }

    void seal() {
        grant = randomUUID();
        jdbc.update("""
                INSERT INTO job_grants (grant_id, registration_id, suite_id, expires_at)
                VALUES (?, ?, ?, now() + interval '1 hour')
                """, grant, registration, suite);
    }

    UUID admit(String experiment) throws Exception {
        return admit(python.resolve(experiment), randomUUID(), null);
    }

    UUID admit(ObjectNode plan, UUID arm, ObjectNode shared) {
        return admit(plan, arm, shared, 1);
    }

    UUID admit(ObjectNode plan, UUID arm, ObjectNode shared, int concurrency) {
        return admit(plan, arm, shared, concurrency, study, registration);
    }

    UUID admitInAnotherStudy(String experiment) throws Exception {
        return admit(python.resolve(experiment), randomUUID(), null, 1, randomUUID(), randomUUID());
    }

    private UUID admit(ObjectNode plan, UUID arm, ObjectNode shared, int concurrency, UUID study, UUID registration) {
        String name = plan.required("experiment_id").asText();
        UUID admission = randomUUID();
        var policy = mapper.createObjectNode().put("concurrency", concurrency)
                .put("formal_latency", plan.required("formal_latency").asBoolean())
                .put("warmup_queries", plan.required("warmup_queries").asInt());
        if (name.equals("model") || name.equals("throttle") || name.equals("scale-model")) {
            policy.putArray("allowed_models").add("mock/test-chat@r1").add("mock/rps@r1");
        }
        if (shared != null) {
            policy.set("index_snapshot", shared);
        } else {
            policy.putObject("index_snapshot").put("group_id", admission.toString()).putArray("experiment_ids").add(name);
        }
        // These fault-injection tests seed an isolated scheduler admission, outside the
        // real catalog. Substitute only the exact offline fixture. ControlledWorkflowTest
        // uses the real publication, owner, model identity and submission checks.
        if (plan.at("/research/synthetic").asBoolean() && "fake".equals(plan.at("/research/adapter_id").textValue())) {
            doNothing().when(developmentPlans).verifySubmission(plan, policy, "approver-1", true, grant);
        }
        jdbc.update("""
                INSERT INTO job_admissions
                    (admission_id, owner_id, study_id, registration_id, suite_id, member_id, arm_id, grant_id,
                     experiment_id, plan_ref, plan_digest, execution_policy, expected)
                VALUES (?, 'researcher-1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb, ?::jsonb)
                """, admission, study, registration, suite, member, arm, grant, name,
                plan.required("plan_ref").asText(), plan.required("plan_digest").asText(),
                policy.toString(), plan.toString());
        return admission;
    }

    Duration requestTimeout() {
        return Duration.ofSeconds(10);
    }

    Exchange exchange(String method, String path, JsonNode body, Map<String, String> headers) throws Exception {
        var builder = HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + path))
                .timeout(requestTimeout()).header("Content-Type", "application/json")
                .method(method, body == null ? HttpRequest.BodyPublishers.noBody()
                        : HttpRequest.BodyPublishers.ofByteArray(mapper.writeValueAsBytes(body)));
        headers.forEach(builder::header);
        var response = HTTP.send(builder.build(), HttpResponse.BodyHandlers.ofString());
        return new Exchange(response.statusCode(), response.headers(), mapper.readTree(response.body()), Duration.ZERO);
    }

    Map<String, String> operator() {
        return Map.of("X-Principal-Id", "approver-1", "X-Role", "approver", "X-Proxy-Secret", PROXY);
    }

    Exchange submit(UUID admission, String key) throws Exception {
        var headers = new java.util.HashMap<>(operator());
        headers.put("Idempotency-Key", key);
        return exchange("POST", JOBS, mapper.createObjectNode().put("admission_id", admission.toString()), headers);
    }

    UUID submit(UUID admission) throws Exception {
        var response = submit(admission, randomUUID().toString());
        assertThat(response.status()).as(response.body().toString()).isEqualTo(202);
        return UUID.fromString(response.body().required("job_id").asText());
    }

    Exchange change(UUID job, String action, ObjectNode body) throws Exception {
        var url = JOBS + "/" + job;
        var get = exchange("GET", url, null, operator());
        assertThat(get.status()).as(get.body().toString()).isEqualTo(200);
        var headers = new java.util.HashMap<>(operator());
        headers.put("Idempotency-Key", randomUUID().toString());
        headers.put("If-Match", get.header("ETag"));
        return exchange("POST", url + "/" + action, body.put("reason", "fixture evidence"), headers);
    }

    Exchange resolve(UUID job, UUID attempt, String disposition) throws Exception {
        return change(job, "resolve", mapper.createObjectNode().put("attempt_id", attempt.toString())
                .put("evidence_digest", EVIDENCE).put("disposition", disposition));
    }

    Exchange callback(UUID job, String method, String path, ObjectNode body) throws Exception {
        String purpose = path.substring(path.lastIndexOf('/') + 1);
        String plan = jdbc.queryForObject("SELECT plan_digest FROM eval_jobs WHERE job_id=?", String.class, job);
        String token = serviceTokens.issue(purpose, job, plan, 1);
        return exchange(method, "/internal/v1/jobs/" + job + "/" + path,
                body.put("run_id", runId(job)).put("lease_epoch", 1), Map.of("Authorization", "Bearer " + token));
    }

    String status(UUID job) {
        return jdbc.queryForObject("SELECT status FROM eval_jobs WHERE job_id=?", String.class, job);
    }

    int count(String sql, Object... params) {
        return jdbc.queryForObject(sql, Integer.class, params);
    }

    void expire(UUID job) {
        jdbc.update("UPDATE eval_jobs SET lease_until=now() - interval '1 second' WHERE job_id=?", job);
    }

    void dispatch(UUID job) {
        int previous = count("SELECT lease_epoch FROM eval_jobs WHERE job_id=?", job);
        await().pollInterval(Duration.ofMillis(40)).atMost(Duration.ofSeconds(8)).until(() -> {
            dispatcher.tick();
            return count("SELECT lease_epoch FROM eval_jobs WHERE job_id=?", job) > previous;
        });
    }

    void expect(UUID job, String... expected) {
        await().atMost(Duration.ofSeconds(20)).until(() ->
                List.of("COMPLETED", "FAILED", "CANCELLED", "NEEDS_REVIEW").contains(status(job)));
        assertThat(status(job)).as("Job %s, reason %s", job,
                jdbc.queryForObject("SELECT reason_code FROM eval_jobs WHERE job_id=?", String.class, job))
                .isIn((Object[]) expected);
    }

    void interrupt(UUID job, String purpose, int index) throws Exception {
        Files.writeString(home.resolve("lose-" + purpose), Integer.toString(index));
        dispatch(job);
        await().atMost(Duration.ofSeconds(20)).until(() -> Files.exists(home.resolve("lost")));
        ENGINE.stop();
    }

    static String runId(UUID job) {
        return job.toString().replace("-", "");
    }

    static Path run(UUID job) {
        return home.resolve("runs").resolve(runId(job));
    }

    JsonNode artifact(UUID job) throws Exception {
        return mapper.readTree(run(job).resolve("artifact-v2/artifact.json").toFile());
    }

    List<Path> files(Path root, String name) throws Exception {
        try (var paths = Files.walk(root)) {
            return paths.filter(path -> path.getFileName().toString().equals(name)).toList();
        }
    }

    List<String> queries(UUID job) throws Exception {
        var queries = new ArrayList<String>();
        for (Path file : files(run(job), "queries")) {
            queries.addAll(Files.readAllLines(file));
        }
        return queries;
    }
}
