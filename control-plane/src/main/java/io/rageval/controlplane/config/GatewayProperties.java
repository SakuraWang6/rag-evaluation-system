package io.rageval.controlplane.config;

import io.rageval.controlplane.api.GatewayException;
import jakarta.validation.Valid;
import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.Positive;
import java.time.Duration;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.springframework.boot.context.properties.ConfigurationProperties;
import org.springframework.validation.annotation.Validated;

@Validated
@ConfigurationProperties("gateway")
public record GatewayProperties(
        Map<String, Provider> providers,
        List<@Valid ModelBinding> models,
        Duration connectTimeout,
        Duration readTimeout,
        Duration callTimeout,
        Duration initialBackoff,
        Duration maxBackoff,
        Duration cacheTtl,
        @Positive @Max(10) int maxAttempts) {

    public GatewayProperties {
        providers = providers == null ? Map.of() : Map.copyOf(providers);
        models = models == null ? List.of() : List.copyOf(models);
        for (Duration d : List.of(connectTimeout, readTimeout, callTimeout, initialBackoff, maxBackoff, cacheTtl)) {
            if (d.toMillis() < 1 || d.compareTo(Duration.ofDays(1)) > 0) {
                throw new IllegalArgumentException("Gateway durations must be between 1 ms and one day");
            }
        }
        if (initialBackoff.compareTo(maxBackoff) > 0) {
            throw new IllegalArgumentException("Initial backoff exceeds maximum backoff");
        }
        var identities = new HashSet<String>();
        for (ModelBinding binding : models) {
            if (binding.dimensions() != null && !Set.of("/v1/embeddings").equals(binding.routes())) {
                throw new IllegalArgumentException("Dimensions require a dedicated embedding route");
            }
            if (!providers.containsKey(binding.provider())
                    || !identities.add(binding.provider() + "/" + binding.model())) {
                throw new IllegalArgumentException("Each frozen model must have one configured provider binding");
            }
        }
    }

    public ModelBinding resolve(String provider, String model, String route) {
        var matches = models.stream()
                .filter(b -> provider == null || b.provider().equals(provider))
                .filter(b -> b.model().equals(model))
                .toList();
        if (matches.isEmpty()) {
            throw new GatewayException(403, "MODEL_NOT_ALLOWED");
        }
        if (matches.size() != 1) {
            throw new GatewayException(422, "PROVIDER_REQUIRED");
        }
        var binding = matches.getFirst();
        if (!binding.routes().contains(route)) {
            throw new GatewayException(404, "UNSUPPORTED_ROUTE");
        }
        String key = providers.get(binding.provider()).apiKey();
        if (key == null || key.isBlank() || key.chars().anyMatch(c -> c < 33 || c > 126)) {
            throw new GatewayException(503, "PROVIDER_UNAVAILABLE");
        }
        return binding;
    }
}
