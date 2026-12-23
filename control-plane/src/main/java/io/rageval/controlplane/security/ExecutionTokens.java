package io.rageval.controlplane.security;

import static java.nio.charset.StandardCharsets.US_ASCII;
import static java.nio.charset.StandardCharsets.UTF_8;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.util.Base64;
import java.util.regex.Pattern;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import org.springframework.util.StringUtils;

/** Internal-only HMAC service credentials. No caller-controlled algorithm or key selection. */
@Service
public class ExecutionTokens {
    private static final String ISSUER = "control-plane";
    private static final String AUDIENCE = "model-gateway/v1";
    private static final String ALGORITHM = "HmacSHA256";
    private static final Base64.Encoder ENCODER = Base64.getUrlEncoder().withoutPadding();
    private static final Pattern DIGEST = Pattern.compile("sha256:[0-9a-f]{64}");
    private record Claims(String iss, String aud, ExecutionPermit permit) {}

    private final SecretKeySpec key;
    private final ObjectMapper mapper;
    private final ExecutionPermitVerifier verifier;
    private final PermitAudit audit;

    ExecutionTokens(@Value("${gateway.hmac-secret}") String secret, ObjectMapper mapper,
                    ExecutionPermitVerifier verifier, PermitAudit audit) {
        byte[] bytes = secret.getBytes(UTF_8);
        if (secret.isBlank() || bytes.length < 32) {
            throw new IllegalArgumentException("Set GATEWAY_HMAC_SECRET to at least 32 secret bytes");
        }
        this.key = new SecretKeySpec(bytes, ALGORITHM);
        this.mapper = mapper;
        this.verifier = verifier;
        this.audit = audit;
    }

    /** Issuing a token does not activate its grant. */
    public String issue(ExecutionPermit permit) {
        try {
            byte[] bytes = mapper.writeValueAsBytes(new Claims(ISSUER, AUDIENCE, permit));
            String payload = ENCODER.encodeToString(bytes);
            return payload + "." + ENCODER.encodeToString(sign(payload));
        } catch (JsonProcessingException e) {
            throw new IllegalStateException("Could not encode execution permit");
        }
    }

    public ExecutionPermit authenticate(String authorizationHeader) {
        ExecutionPermit permit = readSignedClaims(authorizationHeader);
        boolean review = "review".equals(permit.phase());
        String purpose = review ? "REVIEW_CALL" : "MODEL_CALL";
        if (!purpose.equals(permit.purpose())) {
            throw audit.reject(permit, 403, "WRONG_PURPOSE");
        }
        if (!validScope(permit)) {
            throw audit.reject(permit, 403, "INVALID_SCOPE");
        }
        verifier.verify(permit);
        return permit;
    }

    public void recheck(ExecutionPermit permit) {
        verifier.verify(permit);
    }

    public void requireDeclaredModel(ExecutionPermit permit, String provider, String model) {
        for (String binding : permit.allowedModels()) {
            // Model names may contain a slash, e.g. an organization/repository identifier.
            int slash = binding.indexOf('/');
            int revision = binding.lastIndexOf('@');
            if (slash > 0 && revision > slash + 1 && revision < binding.length() - 1
                    && (provider == null || provider.equals(binding.substring(0, slash)))
                    && model.equals(binding.substring(slash + 1, revision))) {
                return;
            }
        }
        throw audit.reject(permit, 403, "MODEL_NOT_ALLOWED");
    }

    public void requireModel(ExecutionPermit permit, String provider, String model, String revision, String route) {
        String identity = provider + "/" + model + "@" + revision;
        if (!permit.allowedModels().contains(identity)) {
            throw audit.reject(permit, 403, "MODEL_FORBIDDEN");
        }
        if (permit.generationModel() != null) {
            String expected = identity.equals(permit.generationModel()) ? "/v1/chat/completions" : "/v1/embeddings";
            if (!expected.equals(route)) {
                throw audit.reject(permit, 403, "MODEL_ROUTE_FORBIDDEN");
            }
        }
    }

    public void requireReviewInput(ExecutionPermit permit, String requestDigest) {
        if ("review".equals(permit.phase()) && !permit.reviewDigest().equals(requestDigest)) {
            throw audit.reject(permit, 403, "REVIEW_INPUT_FORBIDDEN");
        }
    }

    private ExecutionPermit readSignedClaims(String header) {
        if (header == null || !header.regionMatches(true, 0, "Bearer ", 0, 7)) {
            throw invalidToken();
        }
        int separator = header.indexOf('.', 7);
        if (separator <= 7) {
            throw invalidToken();
        }
        String payload = header.substring(7, separator);
        byte[] signature = header.substring(separator + 1).getBytes(US_ASCII);
        if (!MessageDigest.isEqual(ENCODER.encode(sign(payload)), signature)) {
            throw invalidToken();
        }
        try {
            Claims claims = mapper.readValue(Base64.getUrlDecoder().decode(payload), Claims.class);
            if (claims == null || !ISSUER.equals(claims.iss()) || !AUDIENCE.equals(claims.aud())
                    || claims.permit() == null) {
                throw invalidToken();
            }
            return claims.permit();
        } catch (IOException | IllegalArgumentException e) {
            throw invalidToken();
        }
    }

    private GatewayException invalidToken() {
        return audit.reject(null, 401, "INVALID_TOKEN");
    }

    private byte[] sign(String payload) {
        try {
            Mac mac = Mac.getInstance(ALGORITHM);
            mac.init(key);
            return mac.doFinal(payload.getBytes(US_ASCII));
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException("HMAC service unavailable");
        }
    }

    private static boolean validScope(ExecutionPermit permit) {
        if (permit.registrationId() == null || permit.allowedModels().isEmpty()
                || !StringUtils.hasText(permit.authScope()) || !StringUtils.hasText(permit.protocol())
                || !StringUtils.hasText(permit.studyMode()) || !StringUtils.hasText(permit.cachePolicy())) {
            return false;
        }
        if ("review".equals(permit.phase())) {
            return permit.reviewDigest() != null && DIGEST.matcher(permit.reviewDigest()).matches()
                    && permit.jobId() == null && permit.runId() == null && permit.leaseEpoch() == 0
                    && permit.checkpointId() == null && permit.caseId() == null && permit.attemptId() == null;
        }
        if (permit.jobId() == null || !StringUtils.hasText(permit.runId()) || permit.leaseEpoch() < 1
                || permit.planDigest() == null || !DIGEST.matcher(permit.planDigest()).matches()
                || permit.reviewDigest() != null) {
            return false;
        }
        return switch (permit.phase()) {
            case "ingestion", "warmup" -> true;
            case "query" -> permit.checkpointId() != null && permit.attemptId() != null
                    && StringUtils.hasText(permit.caseId());
            case null, default -> false;
        };
    }
}
