package io.rageval.controlplane.ledger;

import static io.rageval.controlplane.api.RequestDigest.sha256;
import static java.nio.charset.StandardCharsets.UTF_8;

import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.security.ExecutionPermit;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;

/** Called inside the first ledger insert transaction. No prompt or client key is persisted. */
record CallKeys(JdbcTemplate jdbc) {
    UUID claim(String key, UUID callId, ExecutionPermit permit, String route, String binding, byte[] canonical) {
        if (key.isBlank() || key.length() > 256) {
            throw new GatewayException(400, "INVALID_IDEMPOTENCY_KEY");
        }
        String scope = sha256("POST " + route + "\n" + permit.registrationId() + "\n" + permit.jobId()
                + "\n" + permit.attemptId() + "\n" + permit.reviewDigest(), permit.authScope().getBytes(UTF_8));
        String keyHash = sha256("key", key.getBytes(UTF_8));
        String context = binding + "\n" + permit.phase();
        if (permit.repetition() != null && !"query".equals(permit.phase())) {
            context += "\n" + permit.repetition() + "\n" + permit.warmupIndex();
        }
        String request = sha256(context, canonical);
        int count = jdbc.update("""
                INSERT INTO gateway_call_keys (scope_hash, key_hash, request_hash, call_id)
                VALUES (?, ?, ?, ?) ON CONFLICT (scope_hash, key_hash) DO NOTHING
                """, scope, keyHash, request, callId);
        if (count == 1) {
            return callId;
        }
        return jdbc.queryForObject("""
                SELECT request_hash, call_id FROM gateway_call_keys WHERE scope_hash = ? AND key_hash = ?
                """, (rs, row) -> {
            if (!request.equals(rs.getString("request_hash"))) {
                throw new GatewayException(409, "IDEMPOTENCY_CONFLICT");
            }
            return rs.getObject("call_id", UUID.class);
        }, scope, keyHash);
    }
}
