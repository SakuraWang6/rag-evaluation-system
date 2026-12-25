package io.rageval.controlplane.config;

import java.net.URI;
import java.util.Set;

public record Provider(URI baseUrl, String apiKey) {
    public Provider {
        if (baseUrl == null || baseUrl.getHost() == null || baseUrl.getUserInfo() != null
                || baseUrl.getQuery() != null || baseUrl.getFragment() != null
                || !secureOrLocal(baseUrl)) {
            throw new IllegalArgumentException("Provider requires an HTTPS base URL or local development URL");
        }
    }

    private static boolean secureOrLocal(URI url) {
        return "https".equals(url.getScheme()) || ("http".equals(url.getScheme())
                && Set.of("localhost", "127.0.0.1", "[::1]").contains(url.getHost()));
    }

    @Override
    public String toString() {
        return "Provider[redacted]";
    }
}
