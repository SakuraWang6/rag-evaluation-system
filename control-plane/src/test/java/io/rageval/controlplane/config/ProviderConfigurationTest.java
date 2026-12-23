package io.rageval.controlplane.config;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.net.URI;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.boot.context.properties.bind.Binder;
import org.springframework.boot.env.YamlPropertySourceLoader;
import org.springframework.core.io.ClassPathResource;
import org.springframework.mock.env.MockEnvironment;

class ProviderConfigurationTest {
    private static final String CHAT = "/v1/chat/completions";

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
