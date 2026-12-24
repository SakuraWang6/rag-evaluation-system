package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.recovery.QueryRecovery.ReviewRequired;
import io.rageval.controlplane.security.ExecutionPermit;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Optional;
import java.util.TreeMap;
import java.util.UUID;
import java.util.stream.Collectors;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.event.EventListener;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/** Queue ownership is durable. Nothing in a claim transaction contacts Python or a model. */
@Service
public class JobService {
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final StudyQualification qualification;
    private final int leaseSeconds;

    JobService(JobStore store, StudyQualification qualification, @Value("${jobs.lease-seconds:90}") int leaseSeconds) {
        if (leaseSeconds <= 0) {
            throw new IllegalArgumentException("Lease duration must be positive");
        }
        this.store = store;
        this.jdbc = store.jdbc;
        this.qualification = qualification;
        this.leaseSeconds = leaseSeconds;
    }

    @Transactional
    public Optional<Lease> claim(String owner, int maxJobs) {
        // All control-plane replicas share one finite capacity. Serialize only
        // the count and claim, never the execution or heartbeat transactions.
        if (!jdbc.queryForObject("SELECT pg_try_advisory_xact_lock(9823409)", Boolean.class)) {
            return Optional.empty();
        }
        var capacity = jdbc.queryForMap("""
                SELECT count(*) AS active, bool_or((execution_policy->>'formal_latency')::boolean) AS exclusive
                FROM eval_jobs WHERE lease_owner IS NOT NULL
                """);
        long active = (long) capacity.get("active");
        if (active >= maxJobs || Boolean.TRUE.equals(capacity.get("exclusive"))) {
            return Optional.empty();
        }
        var candidates = store.find("""
                WHERE j.status IN ('QUEUED','INTERRUPTED')
                  AND coalesce(j.handoff_due_at, j.created_at) <= statement_timestamp()
                  AND j.reason_code IS DISTINCT FROM 'RESOLVED'
                  AND NOT EXISTS (SELECT FROM study_cancellations WHERE study_id=j.study_id)
                  AND NOT EXISTS (SELECT 1 FROM eval_jobs paused
                      WHERE paused.registration_id = j.registration_id
                        AND (paused.status = 'NEEDS_REVIEW' OR paused.reason_code = 'RESOLVED'))
                  -- Reconcile this registration's interrupted attempts and publications before fresh work.
                  AND NOT EXISTS (SELECT FROM eval_jobs recovery JOIN eval_runs r USING (job_id)
                      WHERE j.status = 'QUEUED' AND recovery.registration_id = j.registration_id
                        AND recovery.status = 'INTERRUPTED'
                        AND (EXISTS (SELECT FROM eval_case_checkpoints c
                              WHERE c.run_pk = r.run_pk AND c.status IN ('IN_FLIGHT','UNKNOWN'))
                          OR EXISTS (SELECT FROM run_events e
                              WHERE e.job_id = recovery.job_id AND e.event_type = 'PUBLISHING')))
                  AND (j.execution_policy #>> '{index_snapshot,source_job_id}' IS NULL
                    OR j.execution_policy #>> '{index_snapshot,source_job_id}' = j.job_id::text
                    OR EXISTS (SELECT 1 FROM eval_jobs source
                        WHERE source.job_id = (j.execution_policy #>> '{index_snapshot,source_job_id}')::uuid
                        AND source.registration_id = j.registration_id AND source.status = 'COMPLETED'))
                ORDER BY coalesce(j.handoff_due_at, j.created_at), j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
                """);
        if (candidates.isEmpty()) {
            return Optional.empty();
        }
        var job = candidates.getFirst();
        if (job.formal() && active > 0) {
            return Optional.empty();
        }
        if (!store.authorized(job.registrationId(), job.grantId())) {
            store.stop(job, "NEEDS_REVIEW", "GRANT_REVOKED");
            return Optional.empty();
        }

        String state = job.epoch() == 0 ? "PREPARING" : "RECOVERING";
        jdbc.update("""
                UPDATE eval_jobs SET lease_epoch = lease_epoch + 1, lease_owner = ?,
                    lease_until = clock_timestamp() + make_interval(secs => ?), status = ?, reason_code = NULL,
                    version = version + 1, updated_at = now() WHERE job_id = ?
                """, owner, leaseSeconds, state, job.id());
        store.event(job, state);
        store.audit("control-plane", job.id(), state, "ALLOW", null, null, null);
        return Optional.of(dispatch(job));
    }

    private Lease dispatch(Job job) {
        ObjectNode payload = store.mapper.createObjectNode();
        payload.put("registration_id", job.registrationId().toString());
        payload.put("grant_id", job.grantId() == null ? null : job.grantId().toString());
        for (String key : List.of("experiment_id", "plan_ref", "plan_digest")) {
            payload.set(key, job.plan().get(key));
        }
        long epoch = job.epoch() + 1;
        payload.put("lease_epoch", epoch);
        payload.set("expected", job.plan());
        payload.set("execution_policy", job.policy());
        payload.set("recovery", store.checkpoints(job));
        return new Lease(job.id(), job.planDigest(), epoch, payload, job.traceId());
    }

    @Transactional
    public List<Lease> sweep() {
        var pending = store.find("""
                WHERE j.status NOT IN ('NEEDS_REVIEW','CANCELLED','FAILED','COMPLETED')
                  AND (j.lease_until <= clock_timestamp() OR EXISTS (
                      SELECT FROM job_grants g WHERE g.registration_id = j.registration_id
                        AND (g.revoked_at IS NOT NULL OR g.expires_at <= clock_timestamp()))
                    OR (j.status = 'QUEUED' AND EXISTS (
                      SELECT FROM eval_jobs source
                      WHERE source.job_id = (j.execution_policy #>> '{index_snapshot,source_job_id}')::uuid
                        AND source.registration_id = j.registration_id AND source.status IN ('FAILED','CANCELLED'))))
                ORDER BY j.lease_until, j.job_id LIMIT 100 FOR UPDATE OF j SKIP LOCKED
                """);
        List<Lease> stops = new ArrayList<>();
        // All jobs are locked. Order studies consistently before taking their event cursors.
        var studies = pending.stream().collect(Collectors.groupingBy(Job::studyId, TreeMap::new, Collectors.toList()));
        studies.forEach((study, jobs) -> sweepStudy(study, jobs, stops));
        return stops;
    }

    private void sweepStudy(UUID study, List<Job> pending, List<Lease> stops) {
        var revoked = new ArrayList<UUID>();
        for (var job : pending) {
            // A study has one immutable registration. A single expired or revoked
            // grant invalidates every arm and cannot become valid again.
            if (!revoked.isEmpty() || !store.authorized(job.registrationId(), job.grantId())) {
                revoked.add(job.id());
            } else if (job.status().equals("QUEUED")) {
                // The source is terminal. Rebuilding would violate the registered A/B comparison.
                store.stop(job, "FAILED", "INDEX_SOURCE_UNAVAILABLE");
            } else if (job.awaitingHandoff()) {
                handoffFailed(job, "LEASE_EXPIRED");
            } else {
                store.stop(job, "INTERRUPTED", "LEASE_EXPIRED");
            }
            if (job.leased()) {
                stops.add(new Lease(job.id(), job.planDigest(), job.epoch(), store.mapper.createObjectNode(), job.traceId()));
            }
        }
        if (!revoked.isEmpty()) {
            store.quarantineRevoked(study, revoked);
        }
    }

    public void bind(Lease lease, String runId) {
        store.transaction("control-plane", lease.jobId(), "BIND", () -> {
            Job job = store.lock(lease.jobId());
            job.requireCurrent(lease.planDigest(), lease.leaseEpoch());
            store.checkGrant(job);
            store.confirmHandoff(job, runId);
            return null;
        });
    }

    public boolean active(Lease lease) {
        return jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM eval_jobs j WHERE job_id = ? AND lease_epoch = ?
                    AND plan_digest = ? AND lease_until > clock_timestamp()
                    AND NOT EXISTS (SELECT FROM job_grants g WHERE g.registration_id = j.registration_id
                        AND (revoked_at IS NOT NULL OR expires_at <= clock_timestamp())))
                """, Boolean.class, lease.jobId(), lease.leaseEpoch(), lease.planDigest());
    }

    @Transactional
    public void interrupt(Lease lease, String reasonCode) {
        finishLease(lease, "INTERRUPTED", reasonCode);
    }

    @Transactional
    public void reject(Lease lease, String reasonCode) {
        finishLease(lease, "NEEDS_REVIEW", reasonCode);
    }

    private void finishLease(Lease lease, String status, String reason) {
        Job job = store.lock(lease.jobId());
        if (!job.current() || job.epoch() != lease.leaseEpoch() || !job.planDigest().equals(lease.planDigest())) {
            return;
        }
        if (!store.authorized(job.registrationId(), job.grantId())) {
            store.stop(job, "NEEDS_REVIEW", "GRANT_REVOKED");
        } else if (status.equals("INTERRUPTED")) {
            handoffFailed(job, reason);
        } else {
            store.stop(job, status, reason);
        }
    }

    private void handoffFailed(Job job, String reason) {
        // A PUT can reach Python before both the reply and the status lookup are lost.
        if (store.publicationStarted(job)) {
            store.stop(job, "NEEDS_REVIEW", "PUBLICATION_REVIEW");
            return;
        }
        if (jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM eval_case_checkpoints c JOIN eval_runs r USING(run_pk)
                    WHERE r.job_id=? AND c.status IN ('IN_FLIGHT','UNKNOWN'))
                """, Boolean.class, job.id())) {
            store.stop(job, "NEEDS_REVIEW", "UNKNOWN_ATTEMPT");
            return;
        }
        boolean exhausted = jdbc.queryForObject("""
                UPDATE eval_jobs SET handoff_failures=handoff_failures+1,
                    handoff_due_at=dispatch_retry_due(handoff_failures+1)
                WHERE job_id=? RETURNING NOT isfinite(handoff_due_at)
                """, Boolean.class, job.id());
        store.stop(job, "INTERRUPTED", exhausted ? "HANDOFF_RETRY_EXHAUSTED" : reason);
    }

    public boolean verifyGateway(ExecutionPermit permit) {
        return store.transaction("gateway", permit.jobId(), "MODEL_CALL", () -> {
            var existing = store.lookup(permit.jobId());
            if (existing.isEmpty()) {
                return false;
            }
            Job job = existing.get();
            job.requireCurrent(permit.planDigest(), permit.leaseEpoch());
            store.checkGrant(job);
            require(permit.expiresAt() != null && permit.expiresAt().isAfter(Instant.now()), 401, "TOKEN_EXPIRED");
            boolean query = permit.phase().equals("query");
            var scope = job.permit(permit.phase(), query ? permit.checkpointId() : null,
                    query ? permit.caseId() : null, query ? permit.attemptId() : null, permit.expiresAt(),
                    permit.repetition(), permit.warmupIndex());
            require(permit.equals(scope), 403, "INVALID_SCOPE");
            String phase = permit.phase().equals("ingestion") ? "PREPARING" : "RUNNING";
            require(job.status().equals(phase), 403, "INVALID_PHASE");
            if (job.pinnedModels()) {
                // A different gateway replica may handle a queued job or retry. Check its
                // routes against the immutable admission even if the request omits dimensions.
                require(job.plan().at("/research/required_models").equals(job.policy().path("allowed_models")),
                        409, "MODEL_SCOPE_MISMATCH");
                qualification.verifyModels(job.plan());
            }
            if (query) {
                require(jdbc.queryForObject("""
                        SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                            WHERE job_id = ? AND checkpoint_id = ? AND case_id = ? AND attempt_id = ?
                              AND lease_epoch = ? AND status = 'IN_FLIGHT' AND repetition = coalesce(?,repetition))
                        """, Boolean.class, job.id(), permit.checkpointId(), permit.caseId(), permit.attemptId(),
                        job.epoch(), permit.repetition()), 403, "ATTEMPT_CLOSED");
            }
            return true;
        });
    }

    @EventListener
    public void review(ReviewRequired failure) {
        // A post-send interrupt must not immediately close the virtual thread's
        // PostgreSQL socket. Restore the flag only after the transaction commits.
        boolean interrupted = Thread.interrupted();
        try {
            store.transaction("gateway", failure.jobId(), "INDETERMINATE", () -> {
                store.lookup(failure.jobId())
                        .filter(job -> job.current() && job.epoch() == failure.leaseEpoch()
                                && job.registrationId().equals(failure.registrationId()))
                        .filter(job -> jdbc.queryForObject("""
                                SELECT EXISTS (SELECT FROM eval_case_checkpoints JOIN eval_runs USING (run_pk)
                                    WHERE job_id = ? AND checkpoint_id = ? AND attempt_id = ? AND status = 'IN_FLIGHT')
                                """, Boolean.class, job.id(), failure.checkpointId(), failure.attemptId()))
                        .ifPresent(job -> store.stop(job, "NEEDS_REVIEW", "INDETERMINATE"));
                return null;
            });
        } finally {
            if (interrupted) {
                Thread.currentThread().interrupt();
            }
        }
    }
}
