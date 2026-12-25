package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.text.Normalizer;
import java.util.UUID;
import java.util.regex.Pattern;
import org.slf4j.MDC;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** A researcher requests one additional batch against a closed, matching registration.
 * Only a subsequent, independent grant decision can consume that request. */
@Component
@Transactional(propagation = Propagation.MANDATORY)
class ExceptionService {
    private static final Pattern RESTRICTED = Pattern.compile(
            "(?iu)[\\\\{}]|(?:^|[^a-z0-9])/\\S|(?:^|\\s)\\S+/\\S+/\\S+|%2f|%5c|\\.\\.|"
                    + "密钥|口令|令牌|密码|私钥|private\\s+key|authorization|eyJ[\\w-]+\\.[\\w-]+\\.[\\w-]+|"
                    + "(?:^|[^a-z0-9])(?:sk-|gh[oprsu]_|github_pat_|xox[baprs]-|(?:AKIA|ASIA)[A-Z0-9]{16}|"
                    + "bearer|secret|passw(?:or)?d|token|api[\\s_-]*key)");

    static String displayReason(String reason) {
        String normalized = Normalizer.normalize(reason, Normalizer.Form.NFKC);
        return RESTRICTED.matcher(normalized).find() ? null : reason;
    }

    private final JobStore store;
    private final JdbcTemplate jdbc;

    ExceptionService(JobStore store) {
        this.store = store;
        this.jdbc = store.jdbc;
    }

    ObjectNode request(UUID id, String owner, JsonNode body, boolean replay) {
        require(body.size() == 3, 422, "INVALID_REQUEST");
        String expected = digest(body, "registration_digest");
        UUID reference = uuid(body, "reference_registration_id");
        String reason = field(body, "exception_reason");
        require(replay || displayReason(reason) != null, 422, "PRIVATE_EXCEPTION_REASON");
        var registrations = jdbc.queryForList("""
                SELECT registration_digest FROM experiment_registrations
                WHERE registration_id=? AND registered_by=? FOR UPDATE
                """, String.class, id, owner);
        require(!registrations.isEmpty(), 404, "REGISTRATION_NOT_FOUND");
        require(expected.equals(registrations.getFirst()), 409, "REGISTRATION_DRIFT");
        var result = store.mapper.createObjectNode().put("registration_id", id.toString())
                .put("reference_registration_id", reference.toString());
        String digest = StudyManifest.fingerprint(result.deepCopy().put("registration_digest", expected)
                .put("exception_reason", reason).put("requested_by", owner));
        if (replay) {
            require(jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM exception_requests WHERE registration_id=? AND exception_digest=?)
                    """, Boolean.class, id, digest), 409, "EXCEPTION_DRIFT");
        } else {
            require(!jdbc.queryForObject("SELECT EXISTS (SELECT FROM registration_decisions WHERE registration_id=?)",
                    Boolean.class, id), 409, "DECISION_CONFLICT");
            require(jdbc.queryForObject("SELECT eligible_exception_reference(?,?)", Boolean.class, id, reference),
                    409, "INVALID_EXCEPTION_REFERENCE");
            require(jdbc.update("""
                    INSERT INTO exception_requests
                        (registration_id, reference_registration_id, requested_by, exception_reason, exception_digest)
                    VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING
                    """, id, reference, owner, reason, digest) == 1, 409, "EXCEPTION_CONFLICT");
        }
        return result.put("exception_digest", digest);
    }

    /** Called under the target registration lock and all pool locks, in the decision transaction. */
    boolean approveIfRequested(UUID id, String actor, JsonNode body) {
        var requests = jdbc.queryForList("""
                SELECT exception_digest,exception_reason FROM exception_requests WHERE registration_id=?
                """, id);
        if (requests.isEmpty()) {
            require(!body.has("exception_digest"), 409, "EXCEPTION_NOT_REQUESTED");
            return false;
        }
        require(body.has("exception_digest"), 409, "EXCEPTION_APPROVAL_REQUIRED");
        String expected = digest(body, "exception_digest");
        require(expected.equals(requests.getFirst().get("exception_digest")), 409, "EXCEPTION_DRIFT");
        require(displayReason(requests.getFirst().get("exception_reason").toString()) != null,
                409, "PRIVATE_EXCEPTION_REASON");
        require(jdbc.update("""
                INSERT INTO exception_approvals (registration_id, reference_registration_id, exception_digest)
                SELECT registration_id, reference_registration_id, exception_digest
                FROM exception_requests WHERE registration_id=? ON CONFLICT DO NOTHING
                """, id) == 1, 409, "EXCEPTION_ALREADY_USED");
        jdbc.update("""
                INSERT INTO audit_logs(registration_id,actor_id,action,resource_id,decision,reason_code,
                                       request_id,facts_digest)
                VALUES (?,?,'exception.approve',?,'ALLOW','EXPLORATORY',?,?)
                """, id, actor, id, MDC.get("trace_id"), expected);
        return true;
    }
}
