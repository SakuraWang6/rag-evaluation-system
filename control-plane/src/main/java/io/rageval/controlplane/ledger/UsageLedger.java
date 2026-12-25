package io.rageval.controlplane.ledger;

import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.security.ExecutionPermit;
import java.util.UUID;
import org.springframework.dao.IncorrectUpdateSemanticsDataAccessException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Repository;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** Each write commits separately. Never hold a database transaction across inference. */
@Repository
@Transactional(propagation = Propagation.REQUIRES_NEW)
public class UsageLedger {
    private final JdbcTemplate jdbc;
    private final CallKeys keys;

    public UsageLedger(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
        this.keys = new CallKeys(jdbc);
    }

    /** Return an existing reference on replay. The key and first attempt commit together. */
    public UUID start(ModelCall call, String key, byte[] canonical) {
        var binding = call.binding();
        if (key != null) {
            String identity = binding.provider() + "/" + binding.model() + "@" + binding.revision();
            UUID original = keys.claim(key, call.callId(), call.permit(), call.route(), identity, canonical);
            if (!call.callId().equals(original)) {
                return original;
            }
        }
        begin(call, 1);
        return call.callId();
    }

    /** A crash after dispatch leaves durable evidence for reconciliation, even if finish never runs. */
    public void begin(ModelCall call, int attemptNo) {
        var binding = call.binding();
        insert(call.callId(), attemptNo, call.permit(), binding.provider(), binding.model(), binding.revision(),
                call.traceId(), call.route(), "INDETERMINATE");
    }

    public UUID external(String key, UUID callId, ExecutionPermit permit, String route, String traceId) {
        if (key == null) {
            throw new GatewayException(400, "IDEMPOTENCY_KEY_REQUIRED");
        }
        UUID original = keys.claim(key, callId, permit, route, "external", new byte[0]);
        if (callId.equals(original)) {
            insert(callId, 1, permit, null, null, null, traceId, route, "UNMETERED_EXTERNAL");
        }
        return original;
    }

    private void insert(UUID callId, int attemptNo, ExecutionPermit permit, String provider,
                        String model, String revision, String traceId, String route, String outcome) {
        jdbc.update("""
                INSERT INTO llm_usage_ledger (
                    registration_id, job_id, run_id, checkpoint_id, case_id, attempt_id,
                    review_digest, phase, trace_id, call_id, attempt_no,
                    provider, model, model_revision, route, repetition, warmup_index, outcome, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? THEN now() END)
                """, permit.registrationId(), permit.jobId(), permit.runId(), permit.checkpointId(),
                permit.caseId(), permit.attemptId(), permit.reviewDigest(), permit.phase(), traceId,
                callId, attemptNo, provider, model, revision, route, permit.repetition(), permit.warmupIndex(),
                outcome, outcome.equals("UNMETERED_EXTERNAL"));
    }

    public void finish(UUID callId, int attemptNo, String outcome, Long latencyMs,
                       Long inputTokens, Long outputTokens, boolean cacheHit) {
        int updated = jdbc.update("""
                UPDATE llm_usage_ledger
                   SET outcome = ?, latency_ms = ?, input_tokens = ?, output_tokens = ?,
                       cache_hit = ?, finished_at = now()
                 WHERE call_id = ? AND attempt_no = ? AND finished_at IS NULL
                """, outcome, latencyMs, inputTokens, outputTokens, cacheHit, callId, attemptNo);
        if (updated != 1) {
            throw new IncorrectUpdateSemanticsDataAccessException("Missing or already finalized usage attempt");
        }
    }
}
