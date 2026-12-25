package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;
import static java.nio.charset.StandardCharsets.UTF_8;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.gateway.CanonicalJson;
import jakarta.servlet.http.HttpServletRequest;
import java.util.Set;
import java.util.UUID;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionTemplate;

@Component
class ReportDelivery {
    private final JobStore store;
    private final GovernanceRequests requests;
    private final Disclosures disclosures;
    private final PythonClient python;
    private final ServiceTokens tokens;
    private final TransactionTemplate transactions;

    ReportDelivery(JobStore store, GovernanceRequests requests, Disclosures disclosures, PythonClient python,
                   ServiceTokens tokens, TransactionTemplate transactions) {
        this.store = store;
        this.requests = requests;
        this.disclosures = disclosures;
        this.python = python;
        this.tokens = tokens;
        this.transactions = transactions;
    }

    ObjectNode read(HttpServletRequest request, UUID disclosure, UUID study, String run, String caseId) {
        return read(request, disclosure, study, run, caseId, null, true);
    }

    ObjectNode summary(HttpServletRequest request, UUID disclosure, UUID study) {
        // A run page never needs the potentially large index of case coordinates.
        return read(request, disclosure, study, null, null, null, false);
    }

    // The diagnostic reader takes the repetition from a verified checkpoint,
    // never from an extra caller-supplied query parameter. Each case still gets
    // its own subject, scope, one-use redemption and final authorization check.
    ObjectNode readCheckpoint(HttpServletRequest request, UUID disclosure, String run, String caseId, int repetition) {
        return read(request, disclosure, null, run, caseId, repetition, false);
    }

    private ObjectNode read(HttpServletRequest request, UUID disclosure, UUID study, String run, String caseId,
                            Integer checkpoint, boolean includeCaseIndex) {
        String resource = run == null ? "report" : "case";
        var scope = requests.run(request, "researcher", resource + ".request", disclosure, null,
                (actor, id, replay) -> {
            var keys = run == null || checkpoint != null ? Set.of("disclosure_id", "report_digest")
                    : Set.of("disclosure_id", "report_digest", "repetition");
            require(id != null && keys.equals(request.getParameterMap().keySet())
                    && keys.stream().allMatch(key -> request.getParameterValues(key).length == 1),
                    422, "INVALID_DISCLOSURE_SCOPE");
            String repetition = checkpoint == null ? request.getParameter("repetition") : checkpoint.toString();
            require(run == null || repetition.matches("[1-9][0-9]{0,8}"), 422, "REPETITION_REQUIRED");
            var grant = disclosures.scope(id, actor, request.getParameter("report_digest"), study, run, caseId,
                    run == null ? 0 : Integer.parseInt(repetition));
            UUID nonce = UUID.randomUUID();
            grant.put("request_id", nonce.toString());
            store.jdbc.update("""
                    INSERT INTO disclosure_requests(request_id,disclosure_id,body_digest) VALUES (?,?,?)
                    """, nonce, id, ServiceTokens.digest(CanonicalJson.bytes(grant)));
            return grant;
        });

        // Commit the one-use request before the engine calls back. Do not hold
        // a database connection while opening or verifying private artifacts.
        ObjectNode result;
        try {
            result = python.report(false, CanonicalJson.bytes(scope));
        } catch (GatewayException failure) {
            requests.deny(Job.field(scope, "subject_id"), resource + ".read", disclosure, failure.code(),
                    Job.digest(scope, "report_digest"));
            throw failure;
        }
        return requests.run(request, "researcher", resource + ".read", disclosure, null, (actor, id, replay) -> {
            require(actor.equals(Job.field(scope, "subject_id")) && store.jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM disclosure_redemptions WHERE request_id=?)
                    """, Boolean.class, uuid(scope, "request_id")), 403, "DISCLOSURE_FORBIDDEN");
            ReportProjection.check(scope, result);
            if (run == null && includeCaseIndex) {
                addCaseIndex(result, uuid(scope, "registration_id"));
            }
            disclosures.lockActive(id);
            return result.put("visibility", "DISCLOSED");
        });
    }

    ObjectNode redeem(String authorization, byte[] body) {
        String hash = ServiceTokens.digest(body);
        UUID id = null;
        try {
            tokens.verifyDisclosure(authorization, body);
            var scope = store.json(new String(body, UTF_8));
            id = uuid(scope, "disclosure_id");
            UUID disclosure = id;
            return transactions.execute(tx -> {
                disclosures.lockActive(disclosure);
                require(store.jdbc.update("""
                        INSERT INTO disclosure_redemptions(request_id)
                        SELECT q.request_id FROM disclosure_requests q JOIN active_disclosures d USING(disclosure_id)
                        WHERE q.request_id=? AND q.disclosure_id=? AND q.body_digest=?
                          AND q.expires_at>clock_timestamp() AND d.study_id=? AND d.registration_id=?
                          AND d.subject_id=? AND d.report_digest=? ON CONFLICT DO NOTHING
                        """, uuid(scope, "request_id"), disclosure, hash, uuid(scope, "study_id"),
                        uuid(scope, "registration_id"), Job.field(scope, "subject_id"),
                        Job.digest(scope, "report_digest")) == 1, 403, "DISCLOSURE_FORBIDDEN");
                requests.audit("engine", "disclosure.redeem", disclosure, "ALLOW", "OK", hash);
                return store.mapper.createObjectNode();
            });
        } catch (GatewayException rejected) {
            requests.deny("engine", "disclosure.redeem", id, rejected.code(), hash);
            throw rejected;
        }
    }

    private void addCaseIndex(ObjectNode result, UUID registration) {
        var items = result.putArray("case_index");
        store.jdbc.query("""
                SELECT r.run_id,s.domain,a.arm_code,c.case_id,c.repetition
                FROM eval_jobs j JOIN eval_runs r USING(job_id) JOIN eval_case_checkpoints c USING(run_pk)
                JOIN benchmark_suites s USING(suite_id) JOIN study_arms a USING(study_id,arm_id)
                WHERE j.registration_id=? AND c.status='VERIFIED' ORDER BY 2,3,1,4,5
                """, rs -> {
            items.addObject().put("run_id", rs.getString(1)).put("domain", rs.getString(2))
                    .put("arm_code", rs.getString(3)).put("case_id", rs.getString(4)).put("repetition", rs.getInt(5));
        }, registration);
    }
}
