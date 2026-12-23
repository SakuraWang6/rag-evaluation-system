package io.rageval.controlplane.api;

import com.fasterxml.jackson.databind.JsonNode;
import io.rageval.controlplane.config.ModelBinding;
import io.rageval.controlplane.security.ExecutionPermit;
import java.util.UUID;

public record ModelCall(UUID callId, String traceId, ExecutionPermit permit, ModelBinding binding,
                        String route, JsonNode body) {
    @Override
    public String toString() {
        return "ModelCall[callId=" + callId + "]";
    }
}
