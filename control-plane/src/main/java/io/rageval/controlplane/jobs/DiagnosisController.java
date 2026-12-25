package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import io.rageval.controlplane.gateway.CanonicalJson;
import jakarta.servlet.http.HttpServletRequest;
import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.function.Consumer;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/** A small read-only vocabulary over the existing, separately approved disclosure. */
@RestController
@RequestMapping("/api/v1/studies/{study}/diagnostics")
@ConditionalOnProperty(name = {"jobs.governance-enabled", "jobs.diagnostics-enabled"}, havingValue = "true")
class DiagnosisController {
    private static final int CASES = 3;
    private final JobStore store;
    private final GovernanceRequests requests;
    private final Disclosures disclosures;
    private final ReportDelivery delivery;

    DiagnosisController(JobStore store, GovernanceRequests requests, Disclosures disclosures, ReportDelivery delivery) {
        this.store = store;
        this.requests = requests;
        this.disclosures = disclosures;
        this.delivery = delivery;
    }

    @GetMapping("/runs/{page}")
    ObjectNode runs(HttpServletRequest request, @PathVariable UUID study, @PathVariable String page) {
        return read(request, study, "runs", plan -> plan.put("page", number(page)));
    }

    @GetMapping("/compare/{left}/{right}")
    ObjectNode compare(HttpServletRequest request, @PathVariable UUID study,
                       @PathVariable String left, @PathVariable String right) {
        return read(request, study, "compare", plan -> {
            require(!left.equals(right), 422, "DISTINCT_RUNS_REQUIRED");
            plan.put("left", runId(left)).put("right", runId(right));
        });
    }

    @GetMapping("/runs/{run}/cases/{caseId}/{repetition}")
    ObjectNode inspect(HttpServletRequest request, @PathVariable UUID study, @PathVariable String run,
                       @PathVariable String caseId, @PathVariable String repetition) {
        return read(request, study, "inspect", plan -> {
            require(caseId.matches("[A-Za-z0-9_-]{1,128}"), 422, "INVALID_CASE");
            plan.put("run_id", runId(run)).putArray("coordinates").addObject()
                    .put("case_id", caseId).put("repetition", number(repetition));
        });
    }

    @GetMapping("/runs/{run}/failures/{page}")
    ObjectNode failures(HttpServletRequest request, @PathVariable UUID study, @PathVariable String run,
                        @PathVariable String page) {
        return read(request, study, "failures", plan -> {
            int current = number(page);
            plan.put("run_id", runId(run)).put("page", current);
            var selected = plan.putArray("coordinates");
            store.jdbc.query("""
                    SELECT c.case_id,c.repetition FROM eval_jobs j JOIN eval_runs r USING(job_id)
                    JOIN eval_case_checkpoints c USING(run_pk)
                    WHERE j.registration_id=? AND r.run_id=? AND c.status='VERIFIED'
                    ORDER BY c.case_id,c.repetition LIMIT ? OFFSET ?
                    """, rs -> {
                selected.addObject().put("case_id", rs.getString(1)).put("repetition", rs.getInt(2));
            }, uuid(plan, "registration_id"), run, CASES + 1, (current - 1L) * CASES);
            require(!selected.isEmpty(), 403, "DISCLOSURE_FORBIDDEN");
            if (selected.size() > CASES) {
                selected.remove(CASES);
                plan.put("next_page", current + 1);
            }
        });
    }

    private ObjectNode read(HttpServletRequest request, UUID study, String tool,
                            Consumer<ObjectNode> select) {
        UUID disclosure = DisclosureController.queryId(request, "disclosure_id");
        var plan = requests.run(request, "researcher", "diagnosis." + tool + ".request", disclosure, null,
                (actor, id, replay) -> {
            var keys = Set.of("disclosure_id", "report_digest");
            require("GET".equals(request.getMethod()) && request.getContentLengthLong() <= 0
                    && request.getHeader("Transfer-Encoding") == null && id != null
                    && keys.equals(request.getParameterMap().keySet())
                    && keys.stream().allMatch(k -> request.getParameterValues(k).length == 1),
                    422, "INVALID_DIAGNOSTIC_REQUEST");
            var scope = disclosures.scope(id, actor, request.getParameter("report_digest"), study, null, null, 0);
            disclosures.lockActive(id);
            select.accept(scope);
            return scope;
        });

        // No open transaction across engine calls. Neither a progress snapshot
        // nor possession of a job permit is a source of report or case access.
        List<ObjectNode> views = new ArrayList<>();
        try {
            if (plan.has("coordinates")) {
                for (var coordinate : plan.required("coordinates")) {
                    views.add(delivery.readCheckpoint(request, disclosure, field(plan, "run_id"),
                            field(coordinate, "case_id"), coordinate.required("repetition").intValue()));
                }
            } else {
                views.add(delivery.summary(request, disclosure, study));
            }
        } catch (GatewayException denied) {
            requests.deny(field(plan, "subject_id"), "diagnosis." + tool + ".read", disclosure, denied.code(),
                    StudyManifest.fingerprint(plan));
            throw denied;
        }

        return requests.run(request, "researcher", "diagnosis." + tool + ".read", disclosure, null,
                (actor, id, replay) -> {
            require(actor.equals(field(plan, "subject_id")), 403, "DISCLOSURE_FORBIDDEN");
            for (var view : views) {
                for (String key : List.of("study_id", "registration_id", "report_digest")) {
                    require(plan.path(key).equals(view.path(key)), 409, "ARTIFACT_INVALID");
                }
                require(Set.of("managed-report/2", "managed-report/3", "managed-report/4").contains(view.path("version").asText()),
                        409, "DIAGNOSTICS_UNAVAILABLE");
            }
            var result = DiagnosisViews.project(tool, plan, views,
                    run -> artifact(uuid(plan, "registration_id"), run));
            require(CanonicalJson.bytes(result).length <= 16384, 409, "DIAGNOSTIC_LIMIT");
            disclosures.lockActive(id);
            return result;
        });
    }

    private String artifact(UUID registration, String run) {
        var digests = store.jdbc.queryForList("""
                SELECT r.artifact_digest FROM eval_runs r JOIN eval_jobs j USING(job_id)
                WHERE j.registration_id=? AND r.run_id=? AND j.status='COMPLETED'
                AND r.record_state='completed' AND r.verified_at IS NOT NULL
                """, String.class, registration, run);
        require(digests.size() == 1 && digests.getFirst() != null
                && digests.getFirst().matches("sha256:[0-9a-f]{64}"), 409, "ARTIFACT_INVALID");
        return digests.getFirst();
    }

    private static int number(String value) {
        require(value.matches("[1-9][0-9]{0,7}"), 422, "INVALID_DIAGNOSTIC_COORDINATE");
        return Integer.parseInt(value);
    }

    private static String runId(String value) {
        require(value.matches("[0-9a-f]{32}"), 422, "INVALID_RUN");
        return value;
    }
}
