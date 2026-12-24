package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import io.rageval.controlplane.api.GatewayException;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.List;
import java.util.Objects;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Semaphore;
import java.util.function.Supplier;
import org.slf4j.MDC;
import org.springframework.context.ApplicationEventPublisher;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.support.SqlArrayValue;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionTemplate;

@Component
class JobStore {
    static final Set<String> TERMINAL = Set.of("CANCELLED", "FAILED", "COMPLETED");
    private static final String SELECT = """
            SELECT j.*, a.owner_id, a.expected, j.lease_until > clock_timestamp() AS current_lease
            FROM eval_jobs j JOIN job_admissions a USING (admission_id)
            """;
    private final ConcurrentHashMap<UUID, Semaphore> cases = new ConcurrentHashMap<>();
    final JdbcTemplate jdbc;
    final ObjectMapper mapper;
    private final TransactionTemplate transactions;
    private final ApplicationEventPublisher events;

    record ProgressChanged(UUID job) {}

    JobStore(JdbcTemplate jdbc, ObjectMapper mapper, TransactionTemplate transactions, ApplicationEventPublisher events) {
        this.events = events;
        this.jdbc = jdbc;
        this.mapper = mapper;
        this.transactions = transactions;
    }

    JsonNode json(String value) {
        try {
            return mapper.readTree(value);
        } catch (JsonProcessingException invalid) {
            throw new IllegalStateException("Invalid job metadata");
        }
    }

    private Job row(ResultSet rs, int row) throws SQLException {
        return new Job(rs.getObject("job_id", UUID.class), rs.getObject("study_id", UUID.class),
                rs.getObject("registration_id", UUID.class), rs.getObject("grant_id", UUID.class),
                rs.getString("owner_id"), rs.getString("status"), rs.getLong("version"),
                rs.getLong("lease_epoch"), rs.getLong("handoff_epoch"),
                rs.getString("lease_owner") != null, rs.getBoolean("current_lease"),
                rs.getString("plan_digest"), json(rs.getString("expected")), json(rs.getString("execution_policy")),
                rs.getInt("completed"), rs.getInt("total"), rs.getString("reason_code"), rs.getString("trace_id"));
    }

    List<Job> find(String clause, Object... args) {
        return jdbc.query(SELECT + clause, this::row, args);
    }

    Optional<Job> lookup(UUID id) {
        return find("WHERE j.job_id = ? FOR UPDATE OF j", id).stream().findFirst();
    }

    Job lock(UUID id) {
        return lookup(id).orElseThrow(() -> new GatewayException(404, "JOB_NOT_FOUND"));
    }

    /** Serialize checks with revocation of any grant in the original registration. */
    boolean authorized(UUID registrationId, UUID grantId) {
        var grants = jdbc.query("""
                SELECT grant_id, revoked_at IS NULL AND expires_at > clock_timestamp() AS valid
                FROM job_grants WHERE registration_id = ? ORDER BY grant_id FOR SHARE
                """, (rs, i) -> new Grant(rs.getObject(1, UUID.class), rs.getBoolean(2)), registrationId);
        if (grantId == null) {
            return grants.isEmpty();
        }
        return grants.stream().allMatch(Grant::valid) && grants.stream().anyMatch(g -> g.id.equals(grantId));
    }

    private record Grant(UUID id, boolean valid) {}

    void checkGrant(Job job) {
        require(authorized(job.registrationId(), job.grantId()), 403, "GRANT_REVOKED");
    }

    ArrayNode checkpoints(Job job) {
        var recovery = mapper.createArrayNode();
        jdbc.query("""
                SELECT jsonb_strip_nulls(jsonb_build_object(
                    'attempt_id', c.attempt_id, 'case_id', c.case_id, 'repetition', c.repetition, 'seed', c.seed,
                    'binding_digest', c.binding_digest, 'status', c.status, 'receipt_ref', c.receipt_ref,
                    'receipt_digest', c.receipt_digest, 'evidence_digest', c.evidence_digest))
                FROM eval_case_checkpoints c JOIN eval_runs r USING (run_pk)
                WHERE r.job_id = ? AND c.status <> 'FAILED' ORDER BY c.repetition, c.case_id
                """, rs -> { recovery.add(json(rs.getString(1))); }, job.id());
        return recovery;
    }

    boolean cancelled(Job job) {
        return job.grantId() != null && jdbc.queryForObject(
                "SELECT EXISTS(SELECT FROM study_cancellations WHERE study_id=?)", Boolean.class, job.studyId());
    }

    boolean publicationStarted(Job job) {
        return jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM run_events WHERE job_id = ? AND event_type = 'PUBLISHING')
                """, Boolean.class, job.id());
    }

    void resetHandoff(Job job) {
        jdbc.update("""
                UPDATE eval_jobs SET handoff_failures=0, handoff_due_at=NULL
                WHERE job_id=? AND handoff_failures>0
                """, job.id());
    }

    void confirmHandoff(Job job, String runId) {
        reserveRun(job, runId);
        if (job.awaitingHandoff()) {
            jdbc.update("""
                    UPDATE eval_jobs SET handoff_epoch=lease_epoch, handoff_failures=0, handoff_due_at=NULL
                    WHERE job_id=?
                    """, job.id());
        }
    }

    void reserveRun(Job job, String runId) {
        require(job.runId().equals(runId), 409, "RUN_CONFLICT");
        jdbc.update("""
                INSERT INTO eval_runs (job_id, run_id, record_ref, record_state)
                VALUES (?, ?, ?, 'running') ON CONFLICT (job_id) DO NOTHING
                """, job.id(), runId, "runs/" + runId + "/run-record.json");
        require(Boolean.TRUE.equals(jdbc.queryForObject("""
                SELECT run_id = ? AND record_state IN ('pending','running')
                FROM eval_runs WHERE job_id = ?
                """, Boolean.class, runId, job.id())), 409, "RUN_CONFLICT");
    }

    // The high-water update is a study-local serialization point. Always lock
    // affected jobs first; count only committed VERIFIED transitions.
    void event(Job job, String type) {
        event(job, type, null, null);
    }

    void event(Job job, String type, String caseId, Integer repetition) {
        long seq = jdbc.queryForObject("""
                INSERT INTO study_event_cursors AS c (study_id, event_seq) VALUES (?, 1)
                ON CONFLICT (study_id) DO UPDATE SET event_seq = c.event_seq + 1 RETURNING event_seq
                """, Long.class, job.studyId());
        boolean dev = job.grantId() == null;
        jdbc.update("""
                INSERT INTO run_events (study_id, job_id, seq, event_type, completed, total, visibility,
                                        job_status, job_completed, job_total, case_id, repetition)
                SELECT j.study_id, j.job_id, ?, ?, s.completed, s.total, ?, j.status, j.completed, j.total, ?, ?
                FROM eval_jobs j JOIN (
                    SELECT study_id, SUM(completed) AS completed, SUM(total) AS total
                    FROM eval_jobs WHERE study_id=? GROUP BY study_id
                ) s USING(study_id) WHERE j.job_id=?
                """, seq, type, dev ? "DEV" : "SEALED_PROGRESS_ONLY", dev ? caseId : null, dev ? repetition : null,
                job.studyId(), job.id());
        if (dev) {
            events.publishEvent(new ProgressChanged(job.id()));
        } else {
            jdbc.update("""
                    UPDATE study_event_cursors c SET progress_seq=c.progress_seq+1,
                        last_completed=p.completed, last_status=p.status
                    FROM study_progress p WHERE c.study_id=p.study_id AND c.study_id=?
                      AND (c.last_completed,c.last_status) IS DISTINCT FROM (p.completed,p.status)
                    """, job.studyId());
        }
    }

    void audit(String actor, UUID id, String action, String decision, String reason, UUID attempt, String evidence) {
        jdbc.update("""
                INSERT INTO job_audit (actor_id, job_id, action, decision, reason_code, attempt_id,
                                       evidence_digest, request_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, actor, id, action, decision, reason, attempt, evidence, requestId());
    }

    private String requestId() {
        return Objects.requireNonNullElse(MDC.get("trace_id"), "internal");
    }

    // Reconcile the local slots with PostgreSQL under the job lock on every
    // admission. A different replica may have received a receipt or taken over.
    void acquireCase(Job job, long active) {
        require(active < job.concurrency(), 429, "CASE_CONCURRENCY_LIMIT");
        int available = job.concurrency() - (int) active;
        var slots = cases.compute(job.id(), (id, prior) ->
                prior != null && prior.availablePermits() == available ? prior : new Semaphore(available));
        require(slots.tryAcquire(), 429, "CASE_CONCURRENCY_LIMIT");
    }

    void releaseCase(Job job) {
        cases.computeIfPresent(job.id(), (id, slots) -> {
            slots.release();
            return slots.availablePermits() >= job.concurrency() ? null : slots;
        });
    }

    /** End a lease, preserving receipt and usage history. INTERRUPTED awaits store reconciliation. */
    void stop(Job job, String status, String reason) {
        cases.remove(job.id());
        if (!status.equals("INTERRUPTED") && !status.equals("QUEUED")) {
            jdbc.update("""
                    UPDATE eval_case_checkpoints SET status = 'UNKNOWN', reason_code = ?,
                        version = version + 1, updated_at = now()
                    WHERE run_pk = (SELECT run_pk FROM eval_runs WHERE job_id = ?) AND status = 'IN_FLIGHT'
                    """, reason, job.id());
        }
        // A confirmed interruption rejoins at the current time. Preserve an existing retry deadline.
        boolean requeue = job.leased() && status.equals("INTERRUPTED");
        jdbc.update("""
                UPDATE eval_jobs SET status = ?, reason_code = ?, lease_owner = NULL, lease_until = NULL,
                    handoff_due_at = CASE WHEN ? THEN coalesce(handoff_due_at, clock_timestamp()) ELSE handoff_due_at END,
                    version = version + 1, updated_at = now() WHERE job_id = ?
                """, status, reason, requeue, job.id());
        event(job, status);
        audit("control-plane", job.id(), status, "ALLOW", reason, null, null);
    }

    /** The caller holds the registration lock. Read evidence in a fresh statement after locking every job. */
    void stopStudy(UUID study, String owner, String reason) {
        var active = new ArrayList<UUID>();
        jdbc.query("SELECT job_id,status FROM eval_jobs WHERE study_id=? ORDER BY job_id FOR UPDATE", rs -> {
            if (!TERMINAL.contains(rs.getString("status"))) {
                active.add(rs.getObject("job_id", UUID.class));
            }
        }, study);
        require(!active.isEmpty(), 409, "NO_ACTIVE_BATCH");
        jdbc.update("INSERT INTO study_cancellations(study_id,requested_by,reason) VALUES (?,?,?)",
                study, owner, reason);
        stopSealedBatch(study, active, false);
    }

    /** The sweeper has locked these jobs and confirmed that their registration is no longer authorized. */
    void quarantineRevoked(UUID study, List<UUID> active) {
        stopSealedBatch(study, active, true);
    }

    private void stopSealedBatch(UUID study, List<UUID> active, boolean revoked) {
        int stopped = jdbc.update("""
                WITH targets AS MATERIALIZED (
                    SELECT j.job_id, CASE
                        WHEN ? THEN 'GRANT_REVOKED'
                        WHEN j.status='PUBLISHING' OR EXISTS (
                            SELECT FROM run_events e WHERE e.job_id=j.job_id AND e.event_type='PUBLISHING'
                        ) THEN 'PUBLICATION_REVIEW'
                        WHEN EXISTS (
                            SELECT FROM eval_case_checkpoints c JOIN eval_runs r USING(run_pk)
                            WHERE r.job_id=j.job_id AND c.status IN ('IN_FLIGHT','UNKNOWN')
                        ) THEN 'UNKNOWN_ATTEMPT'
                        ELSE 'STUDY_CANCELLED' END AS reason
                    FROM eval_jobs j WHERE j.study_id=? AND j.job_id=ANY(?)
                ), stopped AS (
                    UPDATE eval_jobs j SET
                        status=CASE WHEN t.reason='STUDY_CANCELLED' THEN 'CANCELLED' ELSE 'NEEDS_REVIEW' END,
                        reason_code=t.reason, lease_owner=NULL, lease_until=NULL, version=j.version+1, updated_at=now()
                    FROM targets t WHERE j.job_id=t.job_id RETURNING j.job_id,j.status,j.reason_code
                ), fenced AS (
                    UPDATE eval_case_checkpoints c SET status='UNKNOWN', reason_code=s.reason_code,
                        version=c.version+1, updated_at=now()
                    FROM eval_runs r JOIN stopped s USING(job_id) WHERE c.run_pk=r.run_pk AND c.status='IN_FLIGHT'
                )
                INSERT INTO job_audit(actor_id,job_id,action,decision,reason_code,request_id)
                SELECT 'control-plane',job_id,status,'ALLOW',reason_code,? FROM stopped
                """, revoked, study, new SqlArrayValue("uuid", active.toArray()), requestId());
        require(stopped == active.size(), 409, "PARTIAL_BATCH");
        appendStopEvents(study, active, revoked);
        active.forEach(cases::remove);
    }

    private void appendStopEvents(UUID study, List<UUID> active, boolean revoked) {
        // Concurrent sweepers may hold disjoint jobs. Take a fresh aggregate snapshot
        // after the preceding cursor writer commits. Only visible changes advance the
        // public sequence, regardless of how many internal events or sweeps it took.
        jdbc.queryForObject("SELECT event_seq FROM study_event_cursors WHERE study_id=? FOR UPDATE", Long.class, study);
        // Use the same admitted job totals as event(). Revocation always leaves work
        // to review. Owner cancellation can also finish with a clean stop.
        int written = jdbc.update("""
                WITH progress AS (
                    SELECT study_id, sum(completed) AS completed, sum(total) AS total,
                        CASE WHEN ? THEN 'NEEDS_REVIEW'
                             WHEN bool_or(status='NEEDS_REVIEW') THEN 'STOPPED_PENDING_REVIEW'
                             ELSE 'STOPPED' END AS status
                    FROM eval_jobs WHERE study_id=? GROUP BY study_id
                ), cursor AS (
                    UPDATE study_event_cursors c SET event_seq=c.event_seq+?,
                        progress_seq=c.progress_seq + CASE WHEN (c.last_completed,c.last_status)
                            IS DISTINCT FROM (p.completed,p.status) THEN 1 ELSE 0 END,
                        last_completed=p.completed, last_status=p.status
                    FROM progress p WHERE c.study_id=p.study_id
                    RETURNING c.study_id,c.event_seq,c.last_completed,p.total
                )
                INSERT INTO run_events(study_id,job_id,seq,event_type,completed,total,visibility,
                                       job_status,job_completed,job_total)
                SELECT j.study_id,j.job_id,c.event_seq - ? + row_number() OVER (ORDER BY j.job_id),
                       j.status,c.last_completed,c.total,'SEALED_PROGRESS_ONLY',j.status,j.completed,j.total
                FROM eval_jobs j JOIN cursor c USING(study_id) WHERE j.job_id=ANY(?)
                """, revoked, study, active.size(), active.size(), new SqlArrayValue("uuid", active.toArray()));
        require(written == active.size(), 409, "PARTIAL_BATCH");
    }

    <T> T transaction(String actor, UUID id, String action, Supplier<T> body) {
        return transaction(actor, id, action, 0L, body);
    }

    /** Denied operations roll back before the denial or quarantine is recorded.
     * Conflicting evidence may only quarantine its own still-current lease. */
    <T> T transaction(String actor, UUID id, String action, long callbackEpoch, Supplier<T> body) {
        try {
            return transactions.execute(tx -> body.get());
        } catch (GatewayException denied) {
            transactions.executeWithoutResult(tx -> {
                if (id != null && denied.code().equals("GRANT_REVOKED")) {
                    lookup(id).filter(job -> !TERMINAL.contains(job.status()) && !job.status().equals("NEEDS_REVIEW"))
                            .ifPresent(job -> stop(job, "NEEDS_REVIEW", "GRANT_REVOKED"));
                } else if (callbackEpoch > 0 && Set.of("CHECKPOINT_CONFLICT", "ARTIFACT_INVALID")
                        .contains(denied.code())) {
                    lookup(id).filter(job -> job.current() && job.epoch() == callbackEpoch)
                            .ifPresent(job -> stop(job, "NEEDS_REVIEW", denied.code()));
                }
                audit(actor, id, action, "DENY", denied.code(), null, null);
            });
            throw denied;
        }
    }
}
