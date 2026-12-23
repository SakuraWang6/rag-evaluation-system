package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;
import static java.nio.charset.StandardCharsets.US_ASCII;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.security.MessageDigest;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.UUID;
import org.springframework.stereotype.Component;

/** Read only the public projection. Never serialize an internal job, registration or raw event. */
@Component
class ProgressStore {
    private final JobStore store;
    private final ServiceTokens tokens;

    ProgressStore(JobStore store, ServiceTokens tokens) {
        this.store = store;
        this.tokens = tokens;
    }

    record Target(UUID id, boolean run, String disclosure, String report) {
        String action() {
            return run ? "run.events" : "study.events";
        }
    }

    record Snapshot(String scope, long seq, ObjectNode body) {
        boolean dev() {
            return "DEV".equals(body.path("visibility").asText());
        }

        boolean terminal() {
            return Set.of("COMPLETED", "CANCELLED", "FAILED", "STOPPED", "STOPPED_PENDING_REVIEW")
                    .contains(body.path("status").asText());
        }
    }

    Snapshot read(Target target, String actor, boolean subscription) {
        UUID id = target.id();
        List<Snapshot> rows;
        if (target.run()) {
            rows = store.jdbc.query("""
                    SELECT j.study_id,j.status,j.completed,j.total,
                           COALESCE((SELECT max(seq) FROM run_events WHERE job_id=j.job_id),0) AS seq,
                           j.grant_id IS NULL AS dev
                    FROM eval_jobs j JOIN job_admissions a USING(admission_id)
                    WHERE j.job_id=? AND (
                        (j.grant_id IS NULL AND a.owner_id=? AND ?::text IS NULL AND ?::text IS NULL
                         AND a.expected->>'split' IS DISTINCT FROM 'sealed_test'
                         AND NOT EXISTS(SELECT FROM job_grants g WHERE g.registration_id=j.registration_id))
                        OR (j.grant_id IS NOT NULL AND EXISTS(
                            SELECT FROM active_disclosures d WHERE d.registration_id=j.registration_id
                              AND d.study_id=j.study_id AND d.subject_id=? AND d.disclosure_id::text=?
                              AND d.report_digest=?)))
                    """, (rs, n) -> {
                boolean dev = rs.getBoolean("dev");
                String scope = scope(actor, rs.getString("study_id"), target, target.disclosure());
                var body = fields(rs, dev ? "DEV" : "DISCLOSED").put("run_id", id.toString().replace("-", ""));
                // Disclosed runs are verified and terminal. No pre-disclosure timeline is available.
                return snapshot(scope, dev ? rs.getLong("seq") : 1, body);
            }, id, actor, target.disclosure(), target.report(), actor, target.disclosure(), target.report());
        } else {
            rows = store.jdbc.query("""
                    SELECT p.*, COALESCE(c.progress_seq,0) AS seq,
                       (SELECT d.disclosure_id FROM active_disclosures d
                        WHERE d.study_id=p.study_id AND d.subject_id=p.owner_id
                        ORDER BY d.approved_at DESC, d.disclosure_id LIMIT 1) AS disclosure,
                       NOT EXISTS(SELECT FROM experiment_registrations r JOIN job_grants g USING(registration_id)
                          WHERE r.study_id=p.study_id AND (g.revoked_at IS NOT NULL OR g.expires_at<=clock_timestamp()))
                          AS subscription_allowed
                    FROM study_progress p LEFT JOIN study_event_cursors c USING(study_id)
                    WHERE p.study_id=? AND p.owner_id=?
                    """, (rs, n) -> {
                // Owners retain aggregate reads even when a stream can no longer
                // open. A pending study without any grants can still be watched.
                boolean allowed = rs.getBoolean("subscription_allowed");
                require(!subscription || allowed, 403, "GRANT_REVOKED");
                String disclosure = rs.getString("disclosure");
                var body = fields(rs, disclosure == null ? "SEALED_PROGRESS_ONLY" : "DISCLOSED")
                        .put("study_id", id.toString()).put("subscription_allowed", allowed);
                if (rs.getString("status").startsWith("STOPPED")) {
                    body.put("cancellation", rs.getString("status"));
                }
                return snapshot(scope(actor, id.toString(), target, disclosure), rs.getLong("seq"), body);
            }, id, actor);
        }
        require(!rows.isEmpty(), 403, "PROGRESS_FORBIDDEN");
        return rows.getFirst();
    }

    private String scope(String actor, String study, Target target, String disclosure) {
        return store.mapper.createArrayNode().add("researcher").add(actor).add(study)
                .add(target.run() ? target.id().toString() : null).add(disclosure).add(target.report()).toString();
    }

    private ObjectNode fields(ResultSet rs, String visibility) throws SQLException {
        return store.mapper.createObjectNode().put("schema_version", 1).put("visibility", visibility)
                .put("completed", rs.getLong("completed")).put("total", rs.getLong("total"))
                .put("status", rs.getString("status"));
    }

    private Snapshot snapshot(String scope, long seq, ObjectNode body) {
        return new Snapshot(scope, seq, body.put("cursor", cursor(scope, seq)));
    }

    private String cursor(String scope, long seq) {
        return String.format(Locale.ROOT, "ev1_%019d_%s", seq, tokens.progressSignature(scope, seq));
    }

    long verify(Snapshot snapshot, String cursor) {
        if (cursor == null) {
            return -1;
        }
        if (cursor.matches("ev1_[0-9]{19}_[A-Za-z0-9_-]{43}")) {
            try {
                long seq = Long.parseLong(cursor.substring(4, 23));
                if (seq <= snapshot.seq() && MessageDigest.isEqual(cursor.getBytes(US_ASCII),
                        cursor(snapshot.scope(), seq).getBytes(US_ASCII))) {
                    return seq;
                }
            } catch (NumberFormatException invalid) {
                // Same denial as an invalid signature or a different principal's cursor.
            }
        }
        throw new GatewayException(403, "INVALID_EVENT_CURSOR");
    }

    /** Only development jobs have a replayable timeline. Bound both the read and the in-memory buffer. */
    List<Snapshot> replay(Target target, Snapshot high, long after, int limit) {
        require(target.run() && high.dev(), 403, "PROGRESS_FORBIDDEN");
        return store.jdbc.query("""
                SELECT seq,event_type,job_status AS status,job_completed AS completed,job_total AS total,
                       case_id,repetition
                FROM run_events WHERE job_id=? AND visibility='DEV' AND seq>? AND seq<=?
                ORDER BY seq LIMIT ?
                """, (rs, n) -> {
            var body = fields(rs, "DEV").put("run_id", high.body().required("run_id").asText())
                    .put("transition", rs.getString("event_type"));
            if (rs.getString("case_id") != null) {
                body.put("case_id", rs.getString("case_id")).put("repetition", rs.getInt("repetition"));
            }
            return snapshot(high.scope(), rs.getLong("seq"), body);
        }, target.id(), after, high.seq(), limit + 1);
    }
}
