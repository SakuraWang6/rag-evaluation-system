package io.rageval.controlplane.config;

import jakarta.validation.constraints.Max;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotEmpty;
import jakarta.validation.constraints.Pattern;
import jakarta.validation.constraints.Positive;
import java.util.Set;

public record ModelBinding(
        @NotBlank @Pattern(regexp = "[a-z0-9_-]+") String provider,
        @NotBlank @Pattern(regexp = "[a-zA-Z0-9_./:-]+") String model,
        @NotBlank @Pattern(regexp = "[a-zA-Z0-9_./:-]+") String revision,
        @Positive int rps,
        @Positive int tpm,
        @Positive int concurrency,
        @Positive int minimumTokens,
        @Positive @Max(65536) Integer dimensions,
        @NotEmpty Set<@Pattern(regexp = "/v1/(chat/completions|embeddings|rerank)") String> routes) {
}
