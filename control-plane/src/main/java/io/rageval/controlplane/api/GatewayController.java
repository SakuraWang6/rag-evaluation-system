package io.rageval.controlplane.api;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.rageval.controlplane.config.GatewayProperties;
import io.rageval.controlplane.gateway.GatewayService;
import io.rageval.controlplane.ledger.UsageLedger;
import io.rageval.controlplane.recovery.QueryRecovery;
import io.rageval.controlplane.security.ExecutionTokens;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
class GatewayController {
    private static final Logger LOG = LoggerFactory.getLogger(GatewayController.class);
    private static final int MAX_REQUEST_BYTES = 4 * 1024 * 1024;
    private static final String EXTERNAL = "/v1/unmetered-external";
    private static final Set<String> ROUTES = Set.of("/v1/chat/completions", "/v1/embeddings", "/v1/rerank");
    private final ExecutionTokens tokens;
    private final GatewayProperties settings;
    private final GatewayService gateway;
    private final QueryRecovery recovery;
    private final UsageLedger ledger;
    private final ObjectMapper mapper;

    GatewayController(ExecutionTokens tokens, GatewayProperties settings, GatewayService gateway,
                      UsageLedger ledger, ObjectMapper mapper, QueryRecovery recovery) {
        this.tokens = tokens;
        this.settings = settings;
        this.gateway = gateway;
        this.ledger = ledger;
        this.mapper = mapper;
        this.recovery = recovery;
    }

    @RequestMapping(value = "/v1/**", produces = MediaType.APPLICATION_JSON_VALUE)
    Object handle(HttpServletRequest request, HttpServletResponse response) throws IOException {
        var permit = tokens.authenticate(request.getHeader("Authorization"));
        String route = request.getRequestURI().substring(request.getContextPath().length());
        if (!"POST".equals(request.getMethod()) || !(ROUTES.contains(route) || EXTERNAL.equals(route))) {
            throw new GatewayException(404, "UNSUPPORTED_ROUTE");
        }
        UUID callId = UUID.fromString(response.getHeader("X-Call-Id"));
        String trace = response.getHeader("X-Trace-Id");
        String key = request.getHeader("Idempotency-Key");
        byte[] raw = request.getInputStream().readNBytes(MAX_REQUEST_BYTES + 1);
        if (raw.length > MAX_REQUEST_BYTES) {
            throw new GatewayException(413, "REQUEST_TOO_LARGE");
        }
        // A grant may expire or be revoked while the client is uploading.
        tokens.recheck(permit);
        if ("review".equals(permit.phase())) {
            tokens.requireReviewInput(permit, RequestDigest.sha256(route, raw));
        }
        if (EXTERNAL.equals(route)) {
            if (raw.length != 0) {
                throw new GatewayException(400, "INVALID_REQUEST");
            }
            UUID original = ledger.external(key, callId, permit, route, trace);
            response.setHeader("X-Call-Id", original.toString());
            return Map.of("call_id", original, "outcome", "UNMETERED_EXTERNAL");
        }

        JsonNode body = parse(raw);
        String provider = request.getHeader("X-Provider");
        String model = body.get("model").textValue();
        tokens.requireDeclaredModel(permit, provider, model);
        var binding = settings.resolve(provider, model, route);
        tokens.requireModel(permit, binding.provider(), binding.model(), binding.revision(), route);
        if (body.has("dimensions") && (binding.dimensions() == null
                || !body.get("dimensions").isInt() || body.get("dimensions").intValue() != binding.dimensions())) {
            throw new GatewayException(422, "EMBEDDING_DIMENSION_DRIFT");
        }
        var call = new ModelCall(callId, trace, permit, binding, route, body);
        try {
            var result = gateway.execute(call, key);
            response.setHeader("X-Call-Id", result.callId().toString());
            return result.body() == null ? Map.of("call_id", result.callId()) : result.body();
        } catch (GatewayException failure) {
            if (failure.indeterminate()) {
                try {
                    recovery.indeterminate(permit, callId);
                } catch (RuntimeException reportingFailure) {
                    // The durable ledger still identifies the call. Never downgrade an ambiguous send.
                    LOG.error("Review notification failed for call_id={}", callId);
                }
            }
            throw failure;
        }
    }

    private JsonNode parse(byte[] raw) {
        JsonNode body;
        try {
            body = mapper.readTree(raw);
        } catch (IOException malformed) {
            throw new GatewayException(400, "INVALID_REQUEST");
        }
        if (body == null || !body.path("model").isTextual() || body.get("model").textValue().isBlank()) {
            throw new GatewayException(400, "INVALID_REQUEST");
        }
        if (body.has("stream") && (!body.get("stream").isBoolean() || body.get("stream").booleanValue())) {
            throw new GatewayException(422, "STREAMING_UNSUPPORTED");
        }
        return body;
    }
}
