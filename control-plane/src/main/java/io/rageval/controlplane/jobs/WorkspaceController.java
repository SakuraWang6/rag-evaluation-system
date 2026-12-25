package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.node.ObjectNode;
import jakarta.servlet.http.HttpServletRequest;
import java.util.Set;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/** Navigation contains only references. Every resource read checks its own scope again. */
@RestController
@RequestMapping("/api/v1")
@ConditionalOnProperty(name = "jobs.governance-enabled", havingValue = "true")
class WorkspaceController {
    private final TrustedIdentity identity;
    private final GovernanceRequests requests;
    private final JobStore store;

    WorkspaceController(TrustedIdentity identity, GovernanceRequests requests, JobStore store) {
        this.identity = identity;
        this.requests = requests;
        this.store = store;
    }

    @GetMapping("/session")
    ObjectNode session(HttpServletRequest request) {
        var actor = identity.read(request);
        require(actor.authenticated(), 401, "UNAUTHENTICATED");
        require(Set.of("approver", "researcher", "custodian").contains(actor.role()), 403, "ROLE_FORBIDDEN");
        return store.mapper.createObjectNode().put("subject_id", actor.id()).put("role", actor.role());
    }

    @GetMapping("/studies")
    ObjectNode studies(HttpServletRequest request) {
        return requests.run(request, "researcher", "study.list", null, null, (actor, target, replay) -> {
            var result = store.mapper.createObjectNode();
            var items = result.putArray("items");
            store.jdbc.query("""
                    SELECT study_id, owner_id=? FROM eval_studies s
                    WHERE owner_id=? OR EXISTS (SELECT FROM active_disclosures d
                        WHERE d.study_id=s.study_id AND d.subject_id=?)
                    ORDER BY created_at DESC,study_id
                    """, rs -> {
                items.addObject().put("study_id", rs.getString(1)).put("owned", rs.getBoolean(2));
            }, actor, actor, actor);
            return result;
        });
    }

    @GetMapping("/registration-history")
    ObjectNode history(HttpServletRequest request) {
        return requests.run(request, "approver", "registration.history", null, null, (actor, target, replay) -> {
            var result = store.mapper.createObjectNode();
            var items = result.putArray("items");
            store.jdbc.query("""
                    SELECT r.registration_id,r.registered_by,coalesce(d.decision,'PENDING'),
                           EXISTS(SELECT FROM study_reports s JOIN verified_studies v USING(registration_id)
                                  WHERE s.registration_id=r.registration_id)
                    FROM experiment_registrations r LEFT JOIN registration_decisions d USING(registration_id)
                    ORDER BY d.decision IS NOT NULL,r.registered_at DESC,r.registration_id
                    """, rs -> {
                items.addObject().put("registration_id", rs.getString(1)).put("registered_by", rs.getString(2))
                        .put("decision", rs.getString(3)).put("reports_available", rs.getBoolean(4));
            });
            return result;
        });
    }
}
