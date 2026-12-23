package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import jakarta.servlet.http.HttpServletRequest;
import java.net.URI;
import java.util.UUID;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestMethod;
import org.springframework.web.bind.annotation.RestController;

@RestController
@RequestMapping("/api/v1")
@ConditionalOnProperty(name = "jobs.governance-enabled", havingValue = "true")
class GovernanceController {
    private final GovernanceRequests requests;
    private final SuiteCatalog catalog;
    private final StudyService studies;
    private final GrantService grants;
    private final JobAdmission admission;

    GovernanceController(GovernanceRequests requests, SuiteCatalog catalog, StudyService studies, GrantService grants,
                         JobAdmission admission) {
        this.admission = admission;
        this.requests = requests;
        this.catalog = catalog;
        this.studies = studies;
        this.grants = grants;
    }

    @PostMapping("/development-admissions")
    ResponseEntity<ObjectNode> development(HttpServletRequest request, @RequestBody JsonNode body) {
        return created("development-admissions", "admission_id", requests.run(request, "researcher",
                "development.admit", null, body, (actor, id, replay) -> admission.development(id, actor, body, replay)));
    }

    @PostMapping("/suites")
    ResponseEntity<ObjectNode> createSuite(HttpServletRequest request, @RequestBody JsonNode body) {
        return created("suites", "suite_id", requests.run(request, "custodian", "suite.create", null, body,
                (actor, id, replay) -> catalog.create(id, body, replay)));
    }

    @GetMapping("/suites")
    ObjectNode suites(HttpServletRequest request) {
        return requests.run(request, "researcher", "suite.list", null, null,
                (actor, target, replay) -> catalog.available());
    }

    @GetMapping("/suites/{id}")
    ObjectNode suite(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "researcher", "suite.read", id, null,
                (actor, target, replay) -> catalog.summary(target));
    }

    @PostMapping("/studies")
    ResponseEntity<ObjectNode> createStudy(HttpServletRequest request, @RequestBody JsonNode body) {
        return created("studies", "study_id", requests.run(request, "researcher", "study.create", null, body,
                (actor, id, replay) -> studies.create(id, actor, body, replay)));
    }

    @GetMapping("/studies/{id}/preview")
    ObjectNode preview(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "researcher", "study.preview", id, null,
                (actor, target, replay) -> studies.preview(target, actor));
    }

    @GetMapping("/studies/{id}")
    ObjectNode progress(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "researcher", "study.progress", id, null,
                (actor, target, replay) -> studies.progress(target, actor));
    }

    @PostMapping("/studies/{id}/cancel")
    ObjectNode cancel(HttpServletRequest request, @PathVariable UUID id, @RequestBody JsonNode body) {
        return requests.run(request, "researcher", "study.cancel", id, body,
                (actor, target, replay) -> studies.cancel(target, actor, body));
    }

    @GetMapping("/studies/{id}/events")
    ObjectNode events(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "researcher", "study.events", id, null, (actor, target, replay) -> {
            // Raw job events include identifiers. Until the aggregate stream
            // exists, the only progress surface is the study snapshot.
            throw new GatewayException(403, "EVENT_STREAM_FORBIDDEN");
        });
    }

    @PostMapping("/registrations")
    ResponseEntity<ObjectNode> register(HttpServletRequest request, @RequestBody JsonNode body) {
        return created("registrations", "registration_id", requests.run(request, "researcher",
                "registration.freeze", null, body, (actor, id, replay) -> studies.register(id, actor, body, replay)));
    }

    @GetMapping("/registrations")
    ObjectNode pending(HttpServletRequest request) {
        return requests.run(request, "approver", "registration.pending", null, null,
                (actor, target, replay) -> studies.pending());
    }

    @GetMapping("/registrations/{id}")
    ObjectNode registration(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "approver", "registration.read", id, null,
                (actor, target, replay) -> studies.registration(target));
    }

    @RequestMapping(value = "/registrations/{id}", method = {
            RequestMethod.PUT, RequestMethod.PATCH, RequestMethod.POST, RequestMethod.DELETE})
    ObjectNode edit(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "researcher", "registration.edit", id, null, (actor, target, replay) -> {
            throw new GatewayException(409, "REGISTRATION_IMMUTABLE");
        });
    }

    @PostMapping("/registrations/{id}/reject")
    ObjectNode reject(HttpServletRequest request, @PathVariable UUID id, @RequestBody JsonNode body) {
        return requests.run(request, "approver", "registration.reject", id, body,
                (actor, target, replay) -> grants.decide(target, actor, body, false, replay));
    }

    @PostMapping("/registrations/{id}/exceptions")
    ObjectNode exception(HttpServletRequest request, @PathVariable UUID id, @RequestBody JsonNode body) {
        return requests.run(request, "researcher", "exception.request", id, body,
                (actor, target, replay) -> grants.requestException(target, actor, body, replay));
    }

    @PostMapping("/grants")
    ObjectNode approve(HttpServletRequest request, @RequestBody JsonNode body) {
        return requests.run(request, "approver", "grant.approve", registrationId(body), body,
                (actor, target, replay) -> grants.decide(uuid(body, "registration_id"), actor, body, true, replay));
    }

    static UUID registrationId(JsonNode body) {
        // Preserve attribution for well-formed denials. Validate malformed IDs inside the audited boundary.
        try {
            return UUID.fromString(body.path("registration_id").asText());
        } catch (IllegalArgumentException invalid) {
            return null;
        }
    }

    @GetMapping("/grants/{id}")
    ResponseEntity<ObjectNode> status(HttpServletRequest request, @PathVariable UUID id) {
        var result = requests.run(request, "approver", "grant.status", id, null,
                (actor, target, replay) -> grants.status(target));
        return ResponseEntity.ok().eTag(result.hasNonNull("revoked_at") ? "\"grant-v2\"" : "\"grant-v1\"").body(result);
    }

    @GetMapping("/grants/{id}/revocation")
    ObjectNode revocation(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "approver", "grant.revocation.read", id, null,
                (actor, target, replay) -> grants.revocation(target, actor));
    }

    @PostMapping("/grants/{id}/revoke")
    ObjectNode revoke(HttpServletRequest request, @PathVariable UUID id, @RequestBody JsonNode body) {
        return requests.run(request, "approver", "grant.revoke", id, body, (actor, target, replay) -> {
            if (!replay) {
                require(request.getHeader("If-Match") != null, 428, "PRECONDITION_REQUIRED");
                require("\"grant-v1\"".equals(request.getHeader("If-Match")), 412, "PRECONDITION_FAILED");
            }
            return grants.revoke(target, actor, body, replay);
        });
    }

    @PostMapping("/studies/{id}/start")
    ResponseEntity<ObjectNode> start(HttpServletRequest request, @PathVariable UUID id, @RequestBody JsonNode body) {
        return ResponseEntity.accepted().body(requests.run(request, "researcher", "study.start", id, body,
                (actor, target, replay) -> studies.start(target, actor, body, replay)));
    }

    static ResponseEntity<ObjectNode> created(String collection, String key, ObjectNode result) {
        return ResponseEntity.created(URI.create("/api/v1/" + collection + "/" + result.required(key).asText()))
                .body(result);
    }
}
