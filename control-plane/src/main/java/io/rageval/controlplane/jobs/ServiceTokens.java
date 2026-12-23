package io.rageval.controlplane.jobs;

import static java.nio.charset.StandardCharsets.US_ASCII;
import static java.nio.charset.StandardCharsets.UTF_8;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.annotation.JsonNaming;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.time.Instant;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Set;
import java.util.UUID;
import java.util.regex.Pattern;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;

/** Short-lived internal credentials. The gateway uses a separate key and audience. */
@Service
public class ServiceTokens {
    private static final Set<String> TO_ENGINE = Set.of(
            "resolve", "resolve-suite", "resolve-batch", "dispatch", "status", "stop", "publication-receipt", "review",
            "freeze-report", "read-report");
    private static final Set<String> TO_CONTROL = Set.of(
            "admit", "heartbeat", "attempts", "receipt", "publish", "artifact");
    private static final Pattern DIGEST = Pattern.compile("sha256:[0-9a-f]{64}");
    private static final Base64.Encoder ENCODER = Base64.getUrlEncoder().withoutPadding();
    private final ObjectMapper mapper;
    private final byte[] key;

    public record Scope(UUID jobId, String planDigest, long leaseEpoch) {}

    @JsonNaming(PropertyNamingStrategies.SnakeCaseStrategy.class)
    private record Claims(String iss, String aud, String purpose, UUID jobId, String planDigest,
                          long leaseEpoch, long exp, String bodyDigest) {}

    ServiceTokens(@Value("${jobs.hmac-secret:}") String secret, ObjectMapper mapper) {
        this.mapper = mapper;
        this.key = secret.isBlank() ? new byte[0] : secret.getBytes(UTF_8);
    }

    void requireConfigured() {
        if (key.length < 32) {
            throw new GatewayException(503, "JOB_CREDENTIALS_UNAVAILABLE");
        }
    }

    public String issue(String purpose, UUID jobId, String planDigest, long leaseEpoch) {
        return issue(purpose, jobId, planDigest, leaseEpoch, new byte[0]);
    }

    String issue(String purpose, UUID jobId, String planDigest, long leaseEpoch, byte[] body) {
        boolean dispatch = TO_ENGINE.contains(purpose);
        if (!dispatch && !TO_CONTROL.contains(purpose)) {
            throw new IllegalArgumentException("Unsupported service operation");
        }
        var claims = new Claims(dispatch ? "control-plane" : "engine", dispatch ? "engine" : "control-plane",
                purpose, jobId, planDigest, leaseEpoch, Instant.now().getEpochSecond() + 60,
                dispatch ? digest(body) : null);
        try {
            String payload = ENCODER.encodeToString(mapper.writeValueAsBytes(claims));
            return payload + "." + ENCODER.encodeToString(sign(payload));
        } catch (IOException failure) {
            throw new IllegalStateException("Cannot encode service credentials");
        }
    }

    /** Each callback must additionally lock and check the live job and original grant. */
    public Scope verify(String authorization, String purpose, UUID jobId) {
        var claims = verifySignature(authorization, "engine", "control-plane");
        if (!TO_CONTROL.contains(purpose) || !purpose.equals(claims.purpose())
                || !jobId.equals(claims.jobId()) || claims.leaseEpoch() < 1
                || claims.planDigest() == null || !DIGEST.matcher(claims.planDigest()).matches()) {
            throw new GatewayException(403, "INVALID_SCOPE");
        }
        return new Scope(jobId, claims.planDigest(), claims.leaseEpoch());
    }

    void verifyDisclosure(String authorization, byte[] body) {
        var claims = verifySignature(authorization, "control-plane", "engine");
        String pin = digest(body);
        if (!"read-report".equals(claims.purpose()) || claims.jobId() != null || claims.leaseEpoch() != 0
                || !pin.equals(claims.planDigest()) || !pin.equals(claims.bodyDigest())) {
            throw new GatewayException(403, "INVALID_SCOPE");
        }
    }

    private Claims verifySignature(String authorization, String issuer, String audience) {
        requireConfigured();
        if (authorization == null || !authorization.startsWith("Bearer ") || authorization.length() > 4096) {
            throw invalid();
        }
        int split = authorization.indexOf('.', 7);
        if (split <= 7) {
            throw invalid();
        }
        String payload = authorization.substring(7, split);
        if (!MessageDigest.isEqual(ENCODER.encode(sign(payload)), authorization.substring(split + 1).getBytes(US_ASCII))) {
            throw invalid();
        }
        Claims claims;
        try {
            claims = mapper.readValue(Base64.getUrlDecoder().decode(payload), Claims.class);
        } catch (IOException | IllegalArgumentException malformed) {
            throw invalid();
        }
        if (claims == null || !issuer.equals(claims.iss()) || !audience.equals(claims.aud())
                || claims.exp() <= Instant.now().getEpochSecond()) {
            throw invalid();
        }
        return claims;
    }

    static String digest(byte[] body) {
        try {
            return "sha256:" + HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(body));
        } catch (GeneralSecurityException impossible) {
            throw new IllegalStateException(impossible);
        }
    }

    private GatewayException invalid() {
        return new GatewayException(401, "INVALID_TOKEN");
    }

    /** Domain separated from both service bearers and model permits. */
    String progressSignature(String scope, long seq) {
        return ENCODER.encodeToString(sign("progress.v1." + digest(scope.getBytes(UTF_8)) + "." + seq));
    }

    private byte[] sign(String payload) {
        requireConfigured();
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            return mac.doFinal(payload.getBytes(US_ASCII));
        } catch (GeneralSecurityException impossible) {
            throw new IllegalStateException("Service signing unavailable");
        }
    }
}
