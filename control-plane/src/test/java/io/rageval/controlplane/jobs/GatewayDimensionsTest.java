package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.GatewayTestSupport;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.config.GatewayProperties;
import io.rageval.controlplane.config.ModelBinding;
import io.rageval.controlplane.security.ExecutionPermit;
import java.io.IOException;
import java.time.Instant;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;

class GatewayDimensionsTest extends GatewayTestSupport {
    private static final String CHAT_MODEL = "mock/test-chat@r1";
    private static final String MODEL = "mock/test-embed-1024@r1";
    private static final String PIN = "sha256:" + "a".repeat(64);
    private static final String INPUT = """
            {"model":"test-embed-1024","input":["synthetic document"]}
            """;

    @Autowired StudyQualification qualification;
    @Autowired GatewayProperties gateway;
    @Autowired JobStore store;
    @Autowired JobService jobs;

    private String token() {
        return activate(new ExecutionPermit("MODEL_CALL", UUID.randomUUID(), UUID.randomUUID(), "run-173",
                UUID.randomUUID(), "case-205", UUID.randomUUID(), null, "sha256:" + "a".repeat(64),
                1L, "query", "DEV", "STANDARD", Set.of(MODEL),
                "vector-test", "OPT_IN_ENABLED", Instant.now().plusSeconds(90)));
    }

    private ObjectNode developmentPlan(String embedding) {
        var plan = mapper.createObjectNode().put("experiment_id", "example").put("split", "dev")
                .put("plan_digest", PIN).put("plan_ref", "resolved-run-plans/example.json")
                .put("release_digest", "b".repeat(64)).put("query_mode", "hybrid")
                .put("formal_latency", false).put("warmup_queries", 0).put("repetitions", 1).put("seed", 17);
        plan.putArray("case_ids").add("example-1");
        plan.putObject("suite_binding").put("owner_id", "owner").put("plan_count", 1)
                .put("batch_digest", PIN).put("deployment_digest", PIN);
        plan.putObject("research").put("adapter_id", "hybrid-rag").put("identity_pinned", true)
                .put("synthetic", false).put("generation_model", CHAT_MODEL).put("embedding_dimension", 1024)
                .putArray("required_models").add(CHAT_MODEL).add(embedding);
        return plan;
    }

    private JobAdmission admission(StudyQualification routes, String embedding) throws IOException {
        var python = mock(PythonClient.class);
        when(python.resolve("example")).thenReturn(developmentPlan(embedding));
        return new JobAdmission(store, new DevelopmentPlans(python, routes), 16);
    }

    @Test
    void duplicateChatCannotReplaceTheDevelopmentEmbeddingRoute() throws Exception {
        var admission = admission(qualification, CHAT_MODEL);
        var request = mapper.createObjectNode().put("experiment_id", "example").put("plan_digest", PIN);
        UUID id = UUID.randomUUID();
        assertThatThrownBy(() -> admission.development(id, "owner", request, false))
                .isInstanceOf(GatewayException.class).hasMessage("MODEL_LOCK_INVALID");
        assertThat(jdbc.queryForObject("SELECT count(*) FROM job_admissions WHERE admission_id=?", Integer.class, id))
                .isZero();
    }

    @Test
    void queuedJobRejectsSameRevisionWithChangedWidthBeforeProviderOrCache() throws Exception {
        // The admitting node pins 1024. The HTTP gateway serves the same provider/model@revision at 1536.
        var bindings = List.of(gateway.resolve("mock", "test-chat", CHAT),
                new ModelBinding("mock", "test-embed", "r1", 100, 600_000, 1, 100, 1024, Set.of(EMBEDDINGS)));
        var prior = new StudyQualification(new GatewayProperties(gateway.providers(), bindings,
                gateway.connectTimeout(), gateway.readTimeout(), gateway.callTimeout(), gateway.initialBackoff(),
                gateway.maxBackoff(), gateway.cacheTtl(), gateway.maxAttempts()));
        var admission = admission(prior, "mock/test-embed@r1");
        var request = mapper.createObjectNode().put("experiment_id", "example").put("plan_digest", PIN)
                .put("cache_policy", "OPT_IN_ENABLED");
        UUID id = UUID.randomUUID(), job = UUID.randomUUID();
        store.transaction("owner", job, "SUBMIT", () -> {
            admission.development(id, "owner", request, false);
            return admission.submit(id, job, new Actor("owner", false));
        });
        assertThat(jobs.claim("node-1536", 1).orElseThrow().jobId()).isEqualTo(job);
        var permit = store.lock(job).permit("ingestion", null, null, null, Instant.now().plusSeconds(45), 1, null);
        assertThat(new JobService(store, prior, 90).verifyGateway(permit)).isTrue();
        respondWith(i -> embeddingSuccess());
        var result = post(tokens.issue(permit), EMBEDDINGS, EMBEDDING_REQUEST, Map.of("X-Provider", "mock"));
        result.assertError(409, false);
        assertThat(result.body().path("code").asText()).isEqualTo("EMBEDDING_DIMENSION_DRIFT");
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
        assertThat(redis.keys("gateway:cache:*")).isEmpty();
        assertThat(jdbc.queryForList("""
                SELECT reason_code FROM gateway_permit_audit WHERE job_id=? AND decision='DENY'
                """, String.class, job)).containsExactly("EMBEDDING_DIMENSION_DRIFT");
    }

    @Test
    void repeatedArmsMustPinExactlyTheSameDimensionAsTheConfiguredRoute() {
        var plan = developmentPlan(MODEL);
        var checked = new HashSet<String>();
        qualification.verifyModels(plan, checked);
        qualification.verifyModels(plan.deepCopy(), checked);

        plan.withObject("/research").put("embedding_dimension", 1536);
        assertThatThrownBy(() -> qualification.verifyModels(plan, checked))
                .isInstanceOf(GatewayException.class).hasMessage("EMBEDDING_DIMENSION_DRIFT");
        plan.withObject("/research").remove("embedding_dimension");
        assertThatThrownBy(() -> qualification.verifyModels(plan, checked))
                .isInstanceOf(GatewayException.class).hasMessage("EMBEDDING_DIMENSION_DRIFT");
    }

    @Test
    void rejectsRequestedResizingBeforeDispatchAndCacheLookup() throws Exception {
        var token = token();
        var bad = mapper.createObjectNode().put("model", "test-embed-1024").put("input", "text");
        post(token, EMBEDDINGS, bad.put("dimensions", 1536).toString()).assertError(422, false);
        post(token, EMBEDDINGS, bad.put("dimensions", "1024").toString()).assertError(422, false);
        post(activate(queryPermit()), CHAT, REQUEST.replace("\"seed\":73", "\"dimensions\":1024"))
                .assertError(422, false);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
    }

    @Test
    void aGenerationOnlyArmCannotDeclareAnyEmbeddingWidth() {
        var plan = mapper.createObjectNode().put("query_mode", "closed_book");
        var research = plan.putObject("research").put("adapter_id", "closed-book").put("generation_model", CHAT_MODEL);
        research.putArray("required_models").add(CHAT_MODEL);
        var checked = new HashSet<String>();
        qualification.verifyModels(plan, checked);
        research.put("embedding_dimension", 1536);
        assertThatThrownBy(() -> qualification.verifyModels(plan, checked))
                .isInstanceOf(GatewayException.class).hasMessage("EMBEDDING_DIMENSION_DRIFT");
    }

    private MockResponse response(String fault) {
        var result = mapper.createObjectNode().put("model", "test-embed-1024");
        var rows = result.putArray("data");
        var row = rows.addObject().put("index", fault.equals("index") ? 1 : 0);
        var vector = row.putArray("embedding");
        for (int i = 0; i < 1024; i++) {
            vector.add(0.25);
        }
        switch (fault) {
            case "long" -> vector.add(0.25);
            case "short" -> vector.remove(0);
            case "value" -> vector.set(0, mapper.getNodeFactory().textNode("0.25"));
            case "extra" -> rows.add(row.deepCopy().put("index", 1));
            case "anonymous" -> result.remove("model");
        }
        return new MockResponse().setBody(result.toString());
    }

    @ParameterizedTest
    @ValueSource(strings = {"short", "long", "index", "value", "extra", "anonymous"})
    void malformedBatchesAreNeverCachedOrRetried(String fault) throws Exception {
        respondWith(i -> response(fault));
        post(token(), EMBEDDINGS, INPUT).assertError(502, true);
        assertThat(requests).hasSize(1);
        assertThat(rows()).extracting("outcome").containsExactly("INDETERMINATE");
        assertThat(redis.keys("gateway:cache:*")).isEmpty();
    }

    @Test
    void validPinnedVectorsCanBeReusedWithoutResizingTheProviderRequest() throws Exception {
        var token = token();
        respondWith(i -> response("valid"));
        assertThat(post(token, EMBEDDINGS, INPUT).status()).isEqualTo(200);
        assertThat(post(token, EMBEDDINGS, INPUT).body().at("/data/0/embedding").size()).isEqualTo(1024);
        assertThat(requests).hasSize(1);
        assertThat(mapper.readTree(requests.getFirst().getBody().readUtf8())).isEqualTo(mapper.readTree(INPUT));
        assertThat(rows()).extracting("outcome").containsExactly("SUCCESS", "CACHE_HIT");
    }
}
