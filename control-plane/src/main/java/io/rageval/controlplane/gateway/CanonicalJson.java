package io.rageval.controlplane.gateway;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectWriter;
import com.fasterxml.jackson.databind.cfg.JsonNodeFeature;
import com.fasterxml.jackson.databind.json.JsonMapper;
import io.rageval.controlplane.api.GatewayException;

/** Gateway request identity only. Python owns the bytes of frozen plans and artifacts. */
public final class CanonicalJson {
    private static final ObjectWriter WRITER = new JsonMapper().writer().with(JsonNodeFeature.WRITE_PROPERTIES_SORTED);

    private CanonicalJson() {}

    public static byte[] bytes(JsonNode body) {
        try {
            return WRITER.writeValueAsBytes(body);
        } catch (JsonProcessingException invalid) {
            throw new GatewayException(400, "INVALID_REQUEST");
        }
    }
}
