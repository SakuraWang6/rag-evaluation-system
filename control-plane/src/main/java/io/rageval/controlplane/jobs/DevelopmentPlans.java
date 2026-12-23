package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.util.UUID;
import org.springframework.stereotype.Component;

/** Resolve the current owner's published development plan at admission and again before enqueue. */
@Component
public class DevelopmentPlans {
    private final PythonClient python;
    private final StudyQualification qualification;

    DevelopmentPlans(PythonClient python, StudyQualification qualification) {
        this.python = python;
        this.qualification = qualification;
    }

    ObjectNode resolve(String experiment, String owner, String digest) {
        ObjectNode plan;
        try {
            plan = python.resolve(experiment);
        } catch (IOException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
        var binding = plan.path("suite_binding");
        require("dev".equals(plan.path("split").textValue())
                && owner.equals(binding.path("owner_id").textValue()), 403, "DEVELOPMENT_FORBIDDEN");
        require(experiment.equals(field(plan, "experiment_id")) && digest.equals(Job.digest(plan, "plan_digest"))
                && binding.path("plan_count").isInt() && binding.get("plan_count").intValue() > 0,
                409, "PLAN_DRIFT");
        Job.digest(binding, "batch_digest");
        Job.digest(binding, "deployment_digest");
        var research = plan.path("research");
        require(research.path("identity_pinned").isBoolean() && research.get("identity_pinned").asBoolean()
                && research.path("synthetic").isBoolean() && !research.get("synthetic").booleanValue(),
                409, "UNVERIFIED_IDENTITY");
        qualification.verifyModels(plan);
        return plan;
    }

    public void verifySubmission(JsonNode plan, JsonNode policy, String owner, boolean approver, UUID grant) {
        require(!approver && grant == null, 403, "DEVELOPMENT_FORBIDDEN");
        require(plan.hasNonNull("suite_binding"), 409, "UNPUBLISHED_PLAN");
        require(plan.equals(resolve(field(plan, "experiment_id"), owner, Job.digest(plan, "plan_digest")))
                && plan.at("/research/required_models").equals(policy.path("allowed_models")), 409, "PLAN_DRIFT");
        ModelStages.resolve(plan, policy);
    }
}
