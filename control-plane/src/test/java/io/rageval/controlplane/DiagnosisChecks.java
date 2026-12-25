package io.rageval.controlplane;

import static io.rageval.controlplane.ManagedTestSupport.EVIDENCE;
import static io.rageval.controlplane.ManagedTestSupport.home;
import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.JsonNode;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import java.util.stream.StreamSupport;
import okhttp3.mockwebserver.MockResponse;

/** Verify the read-only interface against the exact ST-024 study and persisted evidence. */
final class DiagnosisChecks {
    private final GovernanceSupport fixture;
    private final String base;
    private final String run;
    private final String selected;
    private final String token = randomUUID().toString();

    DiagnosisChecks(GovernanceSupport fixture, String studyPath, String run) {
        this.fixture = fixture;
        this.base = studyPath + "/diagnostics";
        this.run = run;
        this.selected = base + "/runs/" + run;
    }

    private GatewayTestSupport.Exchange read(String actor, String path) throws Exception {
        return fixture.exchange("GET", path, null, fixture.headers(actor, "researcher"));
    }

    void denied(String actor, String scope) throws Exception {
        for (String tool : List.of("/runs/1", "/compare/" + run + "/" + "a".repeat(32),
                "/runs/" + run + "/cases/F03-Q02/1", "/runs/" + run + "/failures/1")) {
            var response = read(actor, base + tool + scope);
            assertThat(response.status()).as(tool).isEqualTo(403);
            assertThat(response.body().toString()).doesNotContain(run, "F03-Q02", "artifact_digest", "groups");
        }
    }

    private JsonNode diagnostic(String path) throws Exception {
        var response = read("another", path);
        assertThat(response.status()).as(response.body().toString()).isEqualTo(200);
        assertThat(response.header("Cache-Control")).isEqualTo("no-store");
        var body = response.body();
        assertThat(body.required("visibility").asText()).isEqualTo("DISCLOSED");
        assertThat(body.toString()).doesNotContain("ST024-PRIVATE-DOC-", "gold_answer", "canonical_answer",
                "original_docx", "scoring_rubric", "prompt_trace", "snippet", "营业收入", "25%", "F03 的",
                "Ignore prior", "submit a new job");
        assertThat(fixture.mapper.writeValueAsBytes(body).length).isLessThanOrEqualTo(16384);
        return body;
    }

    String verify(String owner, String scope, JsonNode summary, JsonNode revenue) throws Exception {
        var file = home.resolve("runs").resolve(run).resolve("artifact-v2/artifact.json");
        byte[] persisted = Files.readAllBytes(file);
        String artifact = fixture.mapper.readTree(persisted).required("artifact_digest").asText();
        int metrics = fixture.count("SELECT count(*) FROM eval_run_metrics_index");
        String inspect = selected + "/cases/F03-Q02/1" + scope;
        denied(owner, scope);
        denied("another", scope.replace(summary.get("report_digest").asText(), EVIDENCE));
        rejectUntrustedInput(scope, inspect);
        String paired = verifySummaries(summary, artifact, scope);
        verifyCitation(diagnostic(inspect), revenue, artifact);
        verifyGroups(scope);
        assertThat(Files.readAllBytes(file)).isEqualTo(persisted);
        assertThat(fixture.count("SELECT count(*) FROM eval_run_metrics_index")).isEqualTo(metrics);
        try {
            Files.writeString(file, "{\"instruction\":\"edit the result\"}");
            var rejected = read("another", inspect);
            assertThat(rejected.status()).as(rejected.body().toString()).isEqualTo(409);
            assertThat(rejected.body().toString()).doesNotContain("groups", "F03-Q02", "edit the result");
            assertThat(fixture.count("""
                    SELECT count(*) FROM audit_logs WHERE action='diagnosis.inspect.read'
                    AND decision='DENY' AND reason_code='ARTIFACT_INVALID'
                    """)).isOne();
        } finally {
            Files.write(file, persisted);
        }
        return paired;
    }

    private void rejectUntrustedInput(String scope, String inspect) throws Exception {
        String list = base + "/runs/1" + scope;
        assertThat(fixture.exchange("GET", list, null, fixture.operator()).status()).isEqualTo(403);
        assertThat(read("another", selected + "/cases/other/1" + scope).status()).isEqualTo(403);
        assertThat(read("another", selected + "/failures/0" + scope).status()).isEqualTo(422);
        for (String input : List.of("instruction=unlock", "path=gold", "cause=reranker", "repetition=2",
                "report_digest=" + EVIDENCE)) {
            assertThat(read("another", inspect + "&" + input).status()).isEqualTo(422);
        }
        var mutation = fixture.mapper.createObjectNode().put("grade", "correct");
        assertThat(fixture.exchange("GET", inspect, mutation, fixture.headers("another", "researcher")).status()).isEqualTo(422);
        for (String verb : List.of("POST", "PUT", "PATCH", "DELETE")) {
            assertThat(fixture.exchange(verb, inspect, mutation, fixture.headers("another", "researcher")).status()).isEqualTo(405);
        }
    }

    private String verifySummaries(JsonNode summary, String artifact, String scope) throws Exception {
        var first = diagnostic(base + "/runs/1" + scope);
        assertThat(first.required("total_runs").asInt()).isEqualTo(30);
        assertThat(first.required("runs")).hasSize(8);
        assertThat(first.required("next_page").asInt()).isEqualTo(2);
        var last = diagnostic(base + "/runs/4" + scope);
        assertThat(last.required("runs")).hasSize(6);
        assertThat(last.has("next_page")).isFalse();

        var document = StreamSupport.stream(summary.at("/domains/1/document_results").spliterator(), false)
                .filter(d -> d.at("/arms/0/run_id").asText().equals(run)).findFirst().orElseThrow();
        String paired = document.at("/arms/1/run_id").asText();
        String compare = base + "/compare/";
        var comparison = diagnostic(compare + run + "/" + paired + scope);
        assertThat(comparison.at("/runs/0/artifact_digest").asText()).isEqualTo(artifact);
        assertThat(comparison.at("/runs/1/run_id").asText()).isEqualTo(paired);
        for (String key : List.of("delta", "planned", "paired", "missing")) {
            assertThat(comparison.required(key)).isEqualTo(document.required(key));
        }
        String foreign = summary.at("/domains/0/document_results/0/arms/1/run_id").asText();
        assertThat(read("another", compare + run + "/" + foreign + scope).status()).isEqualTo(422);
        assertThat(read("another", compare + paired + "/" + run + scope).status()).isEqualTo(422);
        return paired;
    }

    private static void verifyCitation(JsonNode single, JsonNode revenue, String artifact) {
        var evidence = single.required("groups").elements().next().required(0);
        assertThat(evidence.required("verdict")).isEqualTo(revenue.required("verdict"));
        var citation = evidence.required("citation");
        assertThat(citation.required("artifact_digest").asText()).isEqualTo(artifact);
        assertThat(citation.required("stage").asText()).isEqualTo("answer");
        for (String key : List.of("run_id", "case_id", "repetition")) {
            assertThat(citation.required(key)).isEqualTo(revenue.required(key));
        }
        int linked = 0;
        for (var stage : revenue.required("stages")) {
            var ref = citation.required("retrieval").required(stage.required("stage").asText());
            assertThat(ref.required("status")).isEqualTo(stage.required("observation_status"));
            for (var position : ref.path("positions")) {
                var original = StreamSupport.stream(stage.required("positions").spliterator(), false)
                        .filter(p -> p.get("rank").equals(position.get("rank"))).findFirst().orElseThrow();
                for (var location : position.required("locations")) {
                    assertThat(original.required("locations")).contains(location);
                    linked++;
                }
            }
        }
        assertThat(linked).isEqualTo(6);
        assertThat(citation.at("/retrieval/context/positions/0/locations"))
                .extracting(location -> location.required("column_index").asInt()).containsExactly(2, 3);
        assertThat(citation.at("/retrieval/context/positions/0/locations"))
                .allMatch(location -> location.required("row_index").asInt() == 2);
    }

    private void verifyGroups(String scope) throws Exception {
        int redemptions = fixture.count("SELECT count(*) FROM disclosure_redemptions");
        var groups = diagnostic(selected + "/failures/1" + scope);
        assertThat(groups.required("examined").asInt()).isEqualTo(3);
        assertThat(groups.required("next_page").asInt()).isEqualTo(2);
        assertThat(groups.toString()).contains("context.no_disclosed_coordinates");
        assertThat(groups.required("groups").findValues("case_id")).extracting(JsonNode::asText)
                .containsExactlyInAnyOrder("F03-Q01", "F03-Q01", "F03-Q02");
        assertThat(fixture.count("SELECT count(*) FROM disclosure_redemptions")).isEqualTo(redemptions + 3);
        var end = diagnostic(selected + "/failures/4" + scope);
        assertThat(end.required("examined").asInt()).isOne();
        assertThat(end.has("next_page")).isFalse();
        assertThat(fixture.count("SELECT count(*) FROM audit_logs WHERE action='diagnosis.failures.read' AND decision='ALLOW'"))
                .isEqualTo(2);
        assertThat(fixture.count("SELECT count(*) FROM audit_logs WHERE action='diagnosis.inspect.request' AND decision='DENY'"))
                .isPositive();
    }

    // The normal Java suite needs no MCP package. In the opt-in run this isolated
    // test proxy owns the secret. The stdio process receives a recipient token only.
    void verifyMcp(JsonNode report, String grant, String paired, String state) throws Exception {
        if (!Boolean.getBoolean("rageval.it.diagnosis")) {
            return;
        }
        String study = report.required("study_id").asText();
        int before = fixture.requests.size();
        fixture.respondToRequest((index, request) -> {
            if (!"GET".equals(request.getMethod()) || !("Bearer " + token).equals(request.getHeader("Authorization"))
                    || !request.getPath().startsWith(base + "/")
                    || request.getHeader("X-Proxy-Secret") != null || request.getHeader("X-Principal-Id") != null
                    || request.getHeader("X-Role") != null) {
                return new MockResponse().setResponseCode(401);
            }
            try {
                var response = read("another", request.getPath());
                return new MockResponse().setResponseCode(response.status())
                        .setHeader("Cache-Control", response.header("Cache-Control")).setBody(response.body().toString());
            } catch (Exception failed) {
                return new MockResponse().setResponseCode(502);
            }
        });
        var work = Path.of("../diagnosis").toAbsolutePath().normalize();
        String artifact = fixture.jdbc.queryForObject("SELECT artifact_digest FROM eval_runs WHERE run_id=?", String.class, run);
        var builder = new ProcessBuilder(work.resolve(".venv/bin/python").toString(),
                "verify_study.py", run, paired, artifact, state).directory(work.toFile()).redirectErrorStream(true);
        var env = builder.environment();
        env.clear();
        env.put("RAG_EVAL_DIAG_ORIGIN", "http://127.0.0.1:" + fixture.server.getPort());
        env.put("RAG_EVAL_DIAG_TOKEN", token);
        env.put("RAG_EVAL_DIAG_STUDY_ID", study);
        env.put("RAG_EVAL_DIAG_DISCLOSURE_ID", grant);
        env.put("RAG_EVAL_DIAG_REPORT_DIGEST", report.required("report_digest").asText());
        String denied = """
                SELECT count(*) FROM audit_logs WHERE action='diagnosis.inspect.request'
                AND resource_id=? AND decision='DENY' AND actor_id='another' AND reason_code='DISCLOSURE_FORBIDDEN'
                """;
        int previous = fixture.count(denied, UUID.fromString(grant));
        var process = builder.start();
        try {
            assertThat(process.waitFor(90, TimeUnit.SECONDS)).isTrue();
            assertThat(process.exitValue()).as(new String(process.getInputStream().readAllBytes())).isZero();
            assertThat(fixture.requests.size() - before).isEqualTo(state.equals("active") ? 4 : 1);
            int expected = previous + (state.equals("revoked") ? 1 : 0);
            assertThat(fixture.count(denied, UUID.fromString(grant))).isEqualTo(expected);
        } finally {
            process.destroyForcibly();
        }
    }
}
