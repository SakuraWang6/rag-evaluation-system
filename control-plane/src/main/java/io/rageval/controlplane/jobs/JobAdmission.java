package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;
import static io.rageval.controlplane.jobs.Job.uuid;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.CorrelationFilter;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** #15 supplies the approved member, arm, original authorization and frozen Python plan. */
@Component
class JobAdmission {
    private final JobStore store;
    private final int maxCases;

    private final PythonClient python;
    private final StudyQualification qualification;

    JobAdmission(JobStore store, PythonClient python, StudyQualification qualification,
                 @Value("${jobs.max-cases:16}") int maxCases) {
        this.python = python;
        this.qualification = qualification;
        this.store = store;
        this.maxCases = maxCases;
    }

    ObjectNode development(UUID id, String owner, JsonNode request, boolean replay) {
        require(request.size() == (request.has("cache_policy") ? 3 : 2), 422, "INVALID_REQUEST");
        String cache = request.has("cache_policy") ? field(request, "cache_policy") : "DISABLED";
        require(Set.of("DISABLED", "OPT_IN_ENABLED").contains(cache), 422, "INVALID_POLICY");
        String experiment = field(request, "experiment_id");
        String digest = Job.digest(request, "plan_digest");
        if (!replay) {
            var plan = resolveDevelopment(experiment, owner, digest);
            require(!plan.path("formal_latency").asBoolean() || cache.equals("DISABLED"), 422, "INVALID_POLICY");
            var policy = store.mapper.createObjectNode().put("concurrency", 1).put("failure_policy", "fail")
                    .put("cache_policy", cache);
            policy.set("formal_latency", plan.required("formal_latency"));
            policy.set("warmup_queries", plan.required("warmup_queries"));
            policy.put("model_profile", ModelStages.resolve(plan, policy).profile());
            policy.set("allowed_models", plan.required("research").required("required_models"));
            validate(plan, policy);
            // Development IDs are local scheduling coordinates. They confer no sealed authority.
            store.jdbc.update("""
                    INSERT INTO job_admissions(admission_id,owner_id,study_id,registration_id,suite_id,member_id,
                        arm_id,experiment_id,plan_ref,plan_digest,execution_policy,expected)
                    VALUES (?,?,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                        gen_random_uuid(),?,?,?,?::jsonb,?::jsonb)
                    """, id, owner, experiment, field(plan, "plan_ref"), digest, policy.toString(), plan.toString());
        }
        return store.mapper.createObjectNode().put("admission_id", id.toString());
    }

    private ObjectNode resolveDevelopment(String experiment, String owner, String digest) {
        ObjectNode plan;
        try {
            plan = python.resolve(experiment);
        } catch (IOException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
        require("dev".equals(plan.path("split").textValue())
                && owner.equals(plan.path("suite_binding").path("owner_id").textValue()),
                403, "DEVELOPMENT_FORBIDDEN");
        require(digest.equals(Job.digest(plan, "plan_digest")), 409, "PLAN_DRIFT");
        var research = plan.path("research");
        var models = research.path("required_models");
        var stages = ModelStages.resolve(plan, store.mapper.createObjectNode());
        require(research.path("identity_pinned").isBoolean() && research.get("identity_pinned").asBoolean()
                && !research.path("synthetic").asBoolean(true) && models.isArray()
                && models.size() == (stages.embeds() ? 2 : 1)
                && field(research, "generation_model").equals(models.get(0).textValue()),
                409, "UNVERIFIED_IDENTITY");
        qualification.verifyModels(research, new HashSet<>());
        return plan;
    }

    Job submit(UUID admissionId, UUID candidate, Actor actor) {
        return submit(admissionId, candidate, actor, null);
    }

    Job startStudyMember(UUID admissionId, UUID study, String researcher) {
        return submit(admissionId, UUID.randomUUID(), new Actor(researcher, false), study);
    }

    private Job submit(UUID admissionId, UUID candidate, Actor actor, UUID study) {
        // Serialize different idempotency keys targeting the same frozen admission.
        var rows = store.jdbc.queryForList("SELECT * FROM job_admissions WHERE admission_id = ? FOR UPDATE", admissionId);
        if (rows.isEmpty()) {
            throw new GatewayException(404, "ADMISSION_NOT_FOUND");
        }
        var row = rows.getFirst();
        UUID registration = (UUID) row.get("registration_id");
        UUID grant = (UUID) row.get("grant_id");
        if (study == null) {
            actor.authorize((String) row.get("owner_id"), grant);
            require(!store.jdbc.queryForObject(
                    "SELECT EXISTS (SELECT FROM experiment_registrations WHERE registration_id=?)",
                    Boolean.class, registration), 403, "STUDY_START_REQUIRED");
        } else {
            require(grant != null && study.equals(row.get("study_id")) && actor.id().equals(row.get("owner_id")),
                    403, "STUDY_FORBIDDEN");
        }
        require(store.authorized(registration, grant), 403, "GRANT_REVOKED");
        var previous = store.find("WHERE j.admission_id = ? FOR UPDATE OF j", admissionId);
        if (!previous.isEmpty()) {
            return previous.getFirst();
        }

        JsonNode plan = store.json(row.get("expected").toString());
        require(study != null || !"sealed_test".equals(plan.path("split").asText()), 403, "STUDY_START_REQUIRED");
        for (String key : List.of("experiment_id", "plan_ref", "plan_digest")) {
            require(field(plan, key).equals(row.get(key).toString()), 409, "PLAN_DRIFT");
        }
        if (study == null && plan.hasNonNull("suite_binding")) {
            require(!actor.approver(), 403, "DEVELOPMENT_FORBIDDEN");
            require(plan.equals(resolveDevelopment(field(plan, "experiment_id"), actor.id(), Job.digest(plan, "plan_digest"))),
                    409, "PLAN_DRIFT");
        }
        JsonNode policy = store.json(row.get("execution_policy").toString());
        int total = validate(plan, policy);
        if (policy.hasNonNull("index_snapshot")) {
            validateSharing(policy.get("index_snapshot"), candidate, field(plan, "experiment_id"),
                    registration, (UUID) row.get("member_id"), grant);
        }
        store.jdbc.update("""
                INSERT INTO eval_jobs (job_id, admission_id, study_id, registration_id, suite_id, member_id,
                    arm_id, grant_id, experiment_id, plan_ref, plan_digest, execution_policy, status, total, trace_id)
                SELECT ?, admission_id, study_id, registration_id, suite_id, member_id, arm_id, grant_id,
                    experiment_id, plan_ref, plan_digest, ?::jsonb, 'QUEUED', ?, ? FROM job_admissions WHERE admission_id = ?
                """, candidate, policy.toString(), total, CorrelationFilter.currentTrace(), admissionId);
        Job job = store.lock(candidate);
        store.event(job, "QUEUED");
        return job;
    }

    int validate(JsonNode plan, JsonNode policy) {
        JsonNode cases = plan.path("case_ids");
        JsonNode repetitions = plan.path("repetitions");
        require(field(plan, "release_digest").matches("[0-9a-f]{64}")
                && cases.isArray() && !cases.isEmpty() && repetitions.isInt() && repetitions.intValue() > 0
                && plan.path("seed").isIntegralNumber() && plan.path("seed").canConvertToLong()
                && plan.path("seed").longValue() <= Long.MAX_VALUE - (repetitions.longValue() - 1)
                && repetitions.longValue() * cases.size() <= Integer.MAX_VALUE, 422, "INVALID_PLAN");
        Set<String> ids = new HashSet<>();
        cases.forEach(id -> require(id.isTextual() && !id.textValue().isBlank() && ids.add(id.textValue()),
                422, "INVALID_PLAN"));
        JsonNode concurrency = policy.path("concurrency");
        require(concurrency.isInt() && concurrency.intValue() > 0 && concurrency.intValue() <= maxCases
                && plan.path("formal_latency").isBoolean()
                && plan.path("formal_latency").equals(policy.path("formal_latency"))
                && plan.path("warmup_queries").isInt() && plan.path("warmup_queries").intValue() >= 0
                && plan.path("warmup_queries").equals(policy.path("warmup_queries"))
                && (!plan.path("formal_latency").asBoolean() || concurrency.intValue() == 1), 422, "INVALID_POLICY");
        require(Set.of("fail", "unavailable").contains(policy.path("failure_policy").asText("fail")),
                422, "INVALID_POLICY");
        if (policy.has("allowed_models")) {
            require(policy.get("allowed_models").isArray(), 422, "INVALID_POLICY");
            policy.get("allowed_models").forEach(item -> require(item.isTextual()
                    && item.textValue().matches("[^/ ]+/.+@[^@ ]+"), 422, "INVALID_POLICY"));
        }
        return repetitions.intValue() * cases.size();
    }

    private void validateSharing(JsonNode snapshot, UUID jobId, String experimentId, UUID registration,
                                 UUID member, UUID grant) {
        JsonNode ids = snapshot.path("experiment_ids");
        field(snapshot, "group_id");
        require(snapshot.isObject() && ids.isArray() && ids.path(0).isTextual()
                && (ids.size() == 1 || ids.size() == 2 && ids.get(1).isTextual() && !ids.get(0).equals(ids.get(1))), 422, "INVALID_SHARING_GROUP");
        if (!snapshot.hasNonNull("source_job_id")) {
            // Both admissions can be frozen before the source Job gets its UUID.
            UUID source = jobId;
            if (!experimentId.equals(ids.get(0).textValue())) {
                var matches = store.jdbc.queryForList("""
                        SELECT job_id FROM eval_jobs WHERE registration_id = ? AND member_id = ?
                          AND grant_id IS NOT DISTINCT FROM ? AND experiment_id = ?
                          AND (execution_policy->'index_snapshot') - 'source_job_id' = ?::jsonb
                        """, UUID.class, registration, member, grant, ids.get(0).textValue(), snapshot.toString());
                require(matches.size() == 1, 403, "SHARING_NOT_AUTHORIZED");
                source = matches.getFirst();
            }
            ((ObjectNode) snapshot).put("source_job_id", source.toString());
        }
        UUID sourceId = uuid(snapshot, "source_job_id");
        if (sourceId.equals(jobId)) {
            require(experimentId.equals(ids.get(0).textValue()), 403, "SHARING_NOT_AUTHORIZED");
        } else {
            require(ids.size() == 2 && experimentId.equals(ids.get(1).textValue()) && store.jdbc.queryForObject("""
                    SELECT EXISTS (SELECT FROM eval_jobs WHERE job_id = ? AND registration_id = ? AND member_id = ?
                        AND grant_id IS NOT DISTINCT FROM ? AND experiment_id = ?
                        AND execution_policy->'index_snapshot' = ?::jsonb)
                    """, Boolean.class, sourceId, registration, member, grant, ids.get(0).textValue(), snapshot.toString()),
                    403, "SHARING_NOT_AUTHORIZED");
        }
    }
}

record Actor(String id, boolean approver) {
    void authorize(String owner, UUID grant) {
        require(approver ? grant == null || !id.equals(owner) : grant == null && id.equals(owner), 403, "JOB_FORBIDDEN");
    }
}
