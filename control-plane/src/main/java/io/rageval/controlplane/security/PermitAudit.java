package io.rageval.controlplane.security;

import io.rageval.controlplane.api.GatewayException;
import java.util.Objects;
import org.slf4j.MDC;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

@Component
@Transactional(propagation = Propagation.REQUIRES_NEW)
class PermitAudit {
    private final JdbcTemplate jdbc;

    PermitAudit(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    public void allow(ExecutionPermit permit) {
        record(permit, "ALLOW", "PERMIT_ACTIVE");
    }

    // Return the exception to the caller so the denial is committed before it is thrown.
    public GatewayException reject(ExecutionPermit permit, int status, String code) {
        record(permit, "DENY", code);
        return new GatewayException(status, code);
    }

    private void record(ExecutionPermit permit, String decision, String reason) {
        jdbc.update("""
                INSERT INTO gateway_permit_audit
                    (registration_id, job_id, checkpoint_id, trace_id, decision, reason_code)
                VALUES (?, ?, ?, ?, ?, ?)
                """, permit == null ? null : permit.registrationId(),
                permit == null ? null : permit.jobId(),
                permit == null ? null : permit.checkpointId(),
                Objects.requireNonNullElse(MDC.get("trace_id"), "internal"), decision, reason);
    }
}
