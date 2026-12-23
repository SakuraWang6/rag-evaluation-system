package io.rageval.controlplane.security;

import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.jobs.JobService;
import org.springframework.context.annotation.Primary;
import org.springframework.stereotype.Component;

/** Managed permits never fall back to a local grant, even on a failed database check. */
@Component
@Primary
class LivePermitVerifier implements ExecutionPermitVerifier {
    private final JobService jobs;
    private final InMemoryPermitRegistry bootstrap;
    private final PermitAudit audit;

    LivePermitVerifier(JobService jobs, InMemoryPermitRegistry bootstrap, PermitAudit audit) {
        this.jobs = jobs;
        this.bootstrap = bootstrap;
        this.audit = audit;
    }

    @Override
    public void verify(ExecutionPermit permit) {
        boolean managed;
        try {
            managed = permit.jobId() != null && jobs.verifyGateway(permit);
        } catch (GatewayException denied) {
            throw audit.reject(permit, denied.status(), denied.code());
        }
        if (managed) {
            audit.allow(permit);
        } else {
            bootstrap.verify(permit);
        }
    }
}
