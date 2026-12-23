package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import io.rageval.controlplane.GatewayTestSupport;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.security.ExecutionPermit;
import java.time.Instant;
import java.util.HashSet;
import java.util.Set;
import java.util.UUID;
import okhttp3.mockwebserver.MockResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;

class GatewayDimensionsTest extends GatewayTestSupport {
    private static final String MODEL = "mock/test-embed-1024@r1";
    private static final String INPUT = """
            {"model":"test-embed-1024","input":["synthetic document"]}
            """;

    @Autowired StudyQualification qualification;

    private String token() {
        return activate(new ExecutionPermit("MODEL_CALL", UUID.randomUUID(), UUID.randomUUID(), "run-173",
                UUID.randomUUID(), "case-205", UUID.randomUUID(), null, "sha256:" + "a".repeat(64),
                1L, "query", "DEV", "STANDARD", Set.of(MODEL),
                "vector-test", "OPT_IN_ENABLED", Instant.now().plusSeconds(90)));
    }

    @Test
    void repeatedArmsMustPinExactlyTheSameDimensionAsTheConfiguredRoute() {
        var research = mapper.createObjectNode().put("generation_model", "mock/test-chat@r1")
                .put("embedding_dimension", 1024);
        research.putArray("required_models").add("mock/test-chat@r1").add(MODEL);
        var checked = new HashSet<String>();
        qualification.verifyModels(research, checked);
        qualification.verifyModels(research.deepCopy(), checked);

        research.put("embedding_dimension", 1536);
        assertThatThrownBy(() -> qualification.verifyModels(research, checked))
                .isInstanceOf(GatewayException.class).hasMessage("EMBEDDING_DIMENSION_DRIFT");
        research.remove("embedding_dimension");
        assertThatThrownBy(() -> qualification.verifyModels(research, checked))
                .isInstanceOf(GatewayException.class).hasMessage("EMBEDDING_DIMENSION_DRIFT");
    }

    @Test
    void rejectsRequestedResizingBeforeDispatchAndCacheLookup() throws Exception {
        var token = token();
        var bad = mapper.createObjectNode().put("model", "test-embed-1024").put("input", "text");
        post(token, EMBEDDINGS, bad.put("dimensions", 1536).toString()).assertError(422, false);
        post(token, EMBEDDINGS, bad.put("dimensions", "1024").toString()).assertError(422, false);
        assertThat(requests).isEmpty();
        assertThat(rows()).isEmpty();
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
