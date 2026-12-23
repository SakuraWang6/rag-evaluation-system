package io.rageval.controlplane.jobs;

import static java.nio.charset.StandardCharsets.UTF_8;

import jakarta.servlet.http.HttpServletRequest;
import java.security.MessageDigest;
import java.util.Collections;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** Only the reverse proxy is trusted to assert one canonical subject and one active role. */
@Component
class TrustedIdentity {
    private final byte[] secret;

    TrustedIdentity(@Value("${jobs.proxy-secret:}") String configured) {
        secret = configured.isBlank() ? new byte[0] : configured.getBytes(UTF_8);
    }

    record Subject(String id, String role, boolean authenticated) {}

    Subject read(HttpServletRequest request) {
        String principal = single(request, "X-Principal-Id");
        String role = single(request, "X-Role");
        String supplied = single(request, "X-Proxy-Secret");
        if (secret.length == 0 || !MessageDigest.isEqual(secret, supplied.getBytes(UTF_8))
                || principal.isBlank() || principal.length() > 256 || !principal.equals(principal.strip())) {
            return new Subject("anonymous", "", false);
        }
        return new Subject(principal, role, true);
    }

    private static String single(HttpServletRequest request, String header) {
        var values = Collections.list(request.getHeaders(header));
        return values.size() == 1 ? values.getFirst() : "";
    }
}
