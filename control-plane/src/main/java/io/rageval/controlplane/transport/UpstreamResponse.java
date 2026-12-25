package io.rageval.controlplane.transport;

import com.fasterxml.jackson.databind.JsonNode;
import java.time.Duration;

public record UpstreamResponse(int status, boolean rejectedBeforeExecution, Duration retryAfter, JsonNode body) {
    @Override
    public String toString() {
        return "UpstreamResponse[status=" + status + "]";
    }
}
