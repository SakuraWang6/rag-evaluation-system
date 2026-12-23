package io.rageval.controlplane.config;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.net.URI;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.NullSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.context.properties.bind.Binder;
import org.springframework.boot.env.YamlPropertySourceLoader;
import org.springframework.core.io.ClassPathResource;
import org.springframework.mock.env.MockEnvironment;

class ProviderConfigurationTest {
    private static final String CHAT = "/v1/chat/completions";
    private static final String EMBED = "/v1/embeddings";

    private static GatewayProperties configure(Integer width, String... routes) {
        var provider = new Provider(URI.create("http://127.0.0.1:9000/v1"), "fixture");
        var binding = new ModelBinding("fixture", "model", "v1", 1, 10, 1, 1, width, Set.of(routes));
        Duration delay = Duration.ofSeconds(1);
        return new GatewayProperties(Map.of("fixture", provider), List.of(binding), delay, delay, delay, delay, delay,
                delay, 1);
    }

    @ParameterizedTest
    @NullSource
    @ValueSource(ints = {0, -1, 65537})
    void embeddingModelsRequireAnExplicitWidthWithinBounds(Integer width) {
        assertThatThrownBy(() -> configure(width, EMBED)).isInstanceOf(IllegalArgumentException.class);
    }

    @ParameterizedTest
    @ValueSource(ints = {1, 1024, 1536, 65536})
    void widthCanOnlyBeDeclaredOnADedicatedEmbeddingRoute(int width) {
        assertThat(configure(width, EMBED).resolve(null, "model", EMBED).dimensions()).isEqualTo(width);
        assertThatThrownBy(() -> configure(width, CHAT)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> configure(width, CHAT, EMBED)).isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> configure(null, CHAT, EMBED)).isInstanceOf(IllegalArgumentException.class);
    }

    private static GatewayProperties isrc(MockEnvironment env) throws IOException {
        env.setProperty("ISRC_LLM_MODEL", "test-model");
        env.setProperty("ISRC_LLM_REVISION", "test-revision");
        var loader = new YamlPropertySourceLoader();
        for (String name : new String[]{"application-isrc.yml", "application.yml"}) {
            loader.load(name, new ClassPathResource(name)).forEach(env.getPropertySources()::addLast);
        }
        return Binder.get(env).bind("gateway", GatewayProperties.class).get();
    }

    @Test
    void emptyIsrcCredentialDoesNotPermitDispatch() throws IOException {
        var settings = isrc(new MockEnvironment());
        var provider = settings.providers().get("isrc");
        assertThat(provider.baseUrl()).isEqualTo(URI.create("https://llmapi.isrc.ac.cn/v1"));
        assertThat(provider.apiKey()).isEmpty();
        assertThatThrownBy(() -> settings.resolve("isrc", "test-model", CHAT))
                .isInstanceOfSatisfying(GatewayException.class, failure -> assertThat(failure.status()).isEqualTo(503));
    }

    @Test
    void profilePinsTheRouteAndUsesOnlyInjectedCredentials() throws IOException {
        var settings = isrc(new MockEnvironment().withProperty("ISRC_LLM_BASE_URL", "http://127.0.0.1:9000/v1")
                .withProperty("ISRC_LLM_API_KEY", "synthetic-test-credential"));
        var provider = settings.providers().get("isrc");
        assertThat(provider.baseUrl().getPort()).isEqualTo(9000);
        assertThat(provider.apiKey()).isEqualTo("synthetic-test-credential");
        assertThat(settings.toString()).doesNotContain(provider.apiKey());
        assertThat(settings.resolve(null, "test-model", CHAT).revision()).isEqualTo("test-revision");
        assertThatThrownBy(() -> settings.resolve(null, "test-model", "/v1/embeddings"))
                .isInstanceOfSatisfying(GatewayException.class, failure -> assertThat(failure.status()).isEqualTo(404));
    }

    @ParameterizedTest
    @ValueSource(strings = {"http://provider.example/v1", "https://user:pass@provider.example/v1",
            "https://provider.example/v1?key=private"})
    void rejectsUnprotectedRemoteProvidersAndSecretsInUrls(String url) {
        assertThatThrownBy(() -> new Provider(URI.create(url), "synthetic")).isInstanceOf(IllegalArgumentException.class);
    }
}
