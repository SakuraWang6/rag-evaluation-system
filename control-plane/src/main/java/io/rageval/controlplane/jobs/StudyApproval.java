package io.rageval.controlplane.jobs;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.Instant;
import java.time.OffsetDateTime;

/** Owner-only projection. Starting still revalidates the manifest and locks the entire grant batch. */
record StudyApproval(State state, String progress, Instant deadline) {
    enum State { UNREGISTERED, PENDING, REJECTED, APPROVED, REVOKED, EXPIRED, UNAVAILABLE }

    // Read the job aggregate, decision and every grant in one database snapshot.
    // A grant for one suite cannot authorize the batch or outlive its shortest permission.
    static final String OWNER_PROGRESS = """
            WITH owner_progress AS (
                SELECT p.study_id,p.owner_id,p.status,p.completed,r.registration_id,g.deadline,
                       CASE
                           WHEN g.revoked THEN 'REVOKED'
                           WHEN g.deadline<=clock_timestamp() THEN 'EXPIRED'
                           WHEN r.registration_id IS NULL THEN 'UNREGISTERED'
                           WHEN d.decision IS NULL THEN 'PENDING'
                           WHEN d.decision='REJECTED' THEN 'REJECTED'
                           WHEN d.decision='APPROVED' AND g.allocated>0 AND (
                               SELECT count(*)=g.allocated AND count(batch_id)=g.allocated
                               FROM registration_suites WHERE registration_id=r.registration_id
                           ) THEN 'APPROVED'
                           ELSE 'UNAVAILABLE'
                       END AS approval_status
                FROM study_progress p
                LEFT JOIN experiment_registrations r USING(study_id)
                LEFT JOIN registration_decisions d USING(registration_id)
                LEFT JOIN LATERAL (
                    SELECT count(s.grant_id) AS allocated, bool_or(j.revoked_at IS NOT NULL) AS revoked,
                           min(j.expires_at) AS deadline
                    FROM job_grants j LEFT JOIN sealed_test_grants s USING(registration_id,suite_id,grant_id)
                    WHERE j.registration_id=r.registration_id
                ) g ON true
                WHERE p.study_id=? AND p.owner_id=?
            )
            """;

    static StudyApproval read(ResultSet row) throws SQLException {
        var deadline = row.getObject("deadline", OffsetDateTime.class);
        return new StudyApproval(State.valueOf(row.getString("approval_status")), row.getString("status"),
                deadline == null ? null : deadline.toInstant());
    }

    boolean requiresPlanCheck() {
        // Only a study without jobs or a cancellation has aggregate status PENDING.
        return state == State.APPROVED && "PENDING".equals(progress) && deadline != null;
    }

    boolean subscriptionAllowed() {
        return switch (state) {
            case REVOKED, EXPIRED, UNAVAILABLE -> false;
            default -> true;
        };
    }

    // Registration and its single decision are immutable. Count only those public
    // milestones in addition to the existing aggregate cursor, never individual grants.
    long revision() {
        return switch (state) {
            case UNREGISTERED -> 0;
            case PENDING -> 1;
            default -> 2;
        };
    }

    ObjectNode describe(ObjectNode result, String conflict) {
        boolean eligible = requiresPlanCheck();
        result.put("approval_status", state.name()).put("can_start", eligible && conflict == null);
        if (eligible && conflict == null) {
            result.put("start_before", deadline.toString());
        } else if (eligible) {
            result.put("start_conflict", conflict);
        }
        return result;
    }
}
