package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.GovernanceController.created;
import static io.rageval.controlplane.jobs.Job.require;
import static java.nio.charset.StandardCharsets.UTF_8;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import jakarta.servlet.http.HttpServletRequest;
import java.util.UUID;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.util.UriUtils;

@RestController
@ConditionalOnProperty(name = "jobs.governance-enabled", havingValue = "true")
class DisclosureController {
    private final GovernanceRequests requests;
    private final StudyReports reports;
    private final Disclosures disclosures;
    private final ReportDelivery delivery;

    DisclosureController(GovernanceRequests requests, StudyReports reports, Disclosures disclosures,
                         ReportDelivery delivery) {
        this.requests = requests;
        this.reports = reports;
        this.disclosures = disclosures;
        this.delivery = delivery;
    }

    @PostMapping("/api/v1/reports")
    ResponseEntity<ObjectNode> freeze(HttpServletRequest request, @RequestBody JsonNode body) {
        return created("reports", "report_id", requests.runPrepared(request, "custodian", "report.freeze", null, body,
                actor -> reports.prepare(body).send(),
                (actor, id, replay, frozen) -> reports.publish(id, actor, body, replay, frozen)));
    }

    @GetMapping("/api/v1/registrations/{id}/reports")
    ObjectNode versions(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "approver", "report.versions", id, null,
                (actor, target, replay) -> reports.versions(target));
    }

    @PostMapping("/api/v1/disclosures")
    ResponseEntity<ObjectNode> approve(HttpServletRequest request, @RequestBody JsonNode body) {
        return created("disclosures", "disclosure_id", requests.run(request, "approver", "disclosure.approve",
                null, body, (actor, id, replay) -> disclosures.approve(id, actor, body, replay)));
    }

    @GetMapping("/api/v1/disclosures/{id}")
    ResponseEntity<ObjectNode> status(HttpServletRequest request, @PathVariable UUID id) {
        var result = requests.run(request, "approver", "disclosure.status", id, null,
                (actor, target, replay) -> disclosures.status(target));
        return ResponseEntity.ok().eTag(result.hasNonNull("revoked_at")
                ? "\"disclosure-v2\"" : "\"disclosure-v1\"").body(result);
    }

    @PostMapping("/api/v1/disclosures/{id}/revoke")
    ObjectNode revoke(HttpServletRequest request, @PathVariable UUID id, @RequestBody JsonNode body) {
        return requests.run(request, "approver", "disclosure.revoke", id, body, (actor, target, replay) -> {
            if (!replay) {
                require(request.getHeader("If-Match") != null, 428, "PRECONDITION_REQUIRED");
                require("\"disclosure-v1\"".equals(request.getHeader("If-Match")), 412, "PRECONDITION_FAILED");
            }
            return disclosures.revoke(target, actor, body, replay);
        });
    }

    @GetMapping("/api/v1/disclosures")
    ObjectNode list(HttpServletRequest request) {
        UUID study = queryId(request, "study_id");
        return requests.run(request, "researcher", "disclosure.list", study, null, (actor, target, replay) -> {
            require(study != null && request.getParameterMap().size() == 1, 422, "STUDY_REQUIRED");
            // Only the trusted actor selects rows. Compare its canonical encoding
            // directly so repeated, merged or malformed conditions cannot match.
            var expected = request.getHeaders("If-Disclosure-Recipient");
            if (expected.hasMoreElements()) {
                require(UriUtils.encode(actor, UTF_8).equals(expected.nextElement()) && !expected.hasMoreElements(),
                        412, "PRECONDITION_FAILED");
            }
            return disclosures.list(study, actor);
        });
    }

    @GetMapping("/api/v1/studies/{id}/report")
    ObjectNode report(HttpServletRequest request, @PathVariable UUID id) {
        return delivery.read(request, queryId(request, "disclosure_id"), id, null, null);
    }

    @GetMapping("/api/v1/runs/{run}/cases/{caseId}")
    ObjectNode inspect(HttpServletRequest request, @PathVariable String run, @PathVariable String caseId) {
        return delivery.read(request, queryId(request, "disclosure_id"), null, run, caseId);
    }

    @PostMapping("/internal/v1/disclosures/authorize")
    ObjectNode authorize(HttpServletRequest request, @RequestBody byte[] body) {
        return delivery.redeem(request.getHeader("Authorization"), body);
    }

    @GetMapping("/api/v1/disclosures/{id}/export")
    ObjectNode export(HttpServletRequest request, @PathVariable UUID id) {
        return requests.run(request, "researcher", "disclosure.export", id, null, (actor, target, replay) -> {
            throw new GatewayException(403, "EXPORT_FORBIDDEN");
        });
    }

    @GetMapping("/api/v1/audit-logs")
    ObjectNode audit(HttpServletRequest request) {
        UUID registration = queryId(request, "registration_id");
        return requests.run(request, "approver", "audit.read", registration, null, (actor, target, replay) -> {
            require(target != null, 422, "REGISTRATION_REQUIRED");
            return requests.history(target, request);
        });
    }

    static UUID queryId(HttpServletRequest request, String key) {
        String[] values = request.getParameterValues(key);
        if (values == null || values.length != 1) {
            return null;
        }
        try {
            return Job.uuid(values[0]);
        } catch (GatewayException invalid) {
            return null; // Report validation failures inside the audited operation.
        }
    }
}
