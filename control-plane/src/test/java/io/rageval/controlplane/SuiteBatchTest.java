package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.RequestDigest;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.dao.DataAccessException;

/** One membership snapshot, independently reviewable executions and exactly one ordinary slot. */
class SuiteBatchTest extends MeteredStudySupport {
    private static String pin(String text) {
        return RequestDigest.sha256(text, new byte[0]);
    }

    private ObjectNode batch(ObjectNode template, int seed, String scorer) {
        var body = template.deepCopy();
        String batch = pin("batch-" + seed + "-" + scorer);
        for (var ref : body.required("plans")) {
            String old = ref.required("experiment_id").asText();
            // The display version has dots, published experiment IDs must be path-safe.
            String id = old + "-" + seed + "-" + scorer.replace('.', '_');
            var plan = plans.get(old).deepCopy().put("experiment_id", id).put("seed", seed)
                    .put("plan_ref", "resolved-run-plans/" + id + ".json")
                    .put("scorer_digest", pin(scorer)).put("plan_digest", pin(id))
                    .put("config_digest", pin(scorer + "-" + ref.required("arm_code").asText()));
            plan.putObject("suite_binding").put("suite_key", body.required("suite_key").textValue())
                    .put("revision", body.required("revision").intValue())
                    .put("manifest_digest", body.required("manifest_digest").asText())
                    .put("arm_code", ref.required("arm_code").asText()).put("batch_digest", batch)
                    .put("plan_count", body.required("plans").size());
            plans.put(id, plan);
            ((ObjectNode) ref).put("experiment_id", id);
        }
        return body;
    }

    private ObjectNode register(ObjectNode preview) throws Exception {
        var request = mapper.createObjectNode().put("study_id", preview.required("study_id").textValue())
                .put("preview_digest", preview.required("preview_digest").textValue());
        return postAs("owner", "researcher", "registrations", request, 201);
    }

    private ObjectNode grant(ObjectNode frozen, int status) throws Exception {
        var body = frozen.deepCopy().put("reason", "independent synthetic review")
                .put("expires_at", Instant.now().plusSeconds(1200).toString());
        body.remove("study_id");
        return postAs("reviewer", "approver", "grants", body, status);
    }

    @Test
    void newRevisionCannotRelabelARegisteredFamily() throws Exception {
        var first = suiteBody("papers", 2);
        postAs("curator", "custodian", "suites", first, 201);
        var revision = pin("second-manifest").substring(7);
        var next = batch(first, 18, "changed").put("revision", 2).put("manifest_digest", revision);
        var current = suites.get("papers").put("revision", 2).put("manifest_digest", revision);
        next.get("plans").forEach(ref -> plans.get(ref.get("experiment_id").asText())
                .withObject("/suite_binding").put("revision", 2).put("manifest_digest", revision));

        current.put("synthetic_source", false);
        assertThat(postAs("curator", "custodian", "suites", next, 409).path("code").asText())
                .isEqualTo("FAMILY_SOURCE_CONFLICT");
        current.put("synthetic_source", true).put("source_dataset", "tatqa");
        assertThat(postAs("curator", "custodian", "suites", next, 409).path("code").asText())
                .isEqualTo("FAMILY_SOURCE_CONFLICT");
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isOne();
        current.put("source_dataset", "qasper");
        postAs("curator", "custodian", "suites", next, 201);
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM holdout_pools")).isOne();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
    }

    @Test
    void registrationRequiresCompletePublishedPlansAndServerDefinedProtocol() throws Exception {
        var body = suiteBody("qasper", 2);
        var plan = plans.get(body.at("/plans/0/experiment_id").asText());
        var binding = (ObjectNode) plan.remove("suite_binding");
        assertThat(postAs("curator", "custodian", "suites", body, 409).path("code").asText())
                .isEqualTo("SUITE_BINDING_DRIFT");
        plan.set("suite_binding", binding);
        var count = binding.remove("plan_count");
        assertThat(postAs("curator", "custodian", "suites", body, 409).path("code").asText())
                .isEqualTo("INCOMPLETE_PLAN_BATCH");
        assertThat(count("SELECT count(*) FROM benchmark_suites")).isZero();
        binding.set("plan_count", count);
        var suite = postAs("curator", "custodian", "suites", body, 201);
        var study = studyBody(List.of(UUID.fromString(suite.required("suite_id").textValue())));
        var version = study.remove("protocol_version");
        postAs("owner", "researcher", "studies", study, 422);
        study.set("protocol_version", version);
        study.withObject("/analysis").putObject("protocol").set("version", version);
        postAs("owner", "researcher", "studies", study, 422);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void changingOnlyScorerOrSeedKeepsCatalogAndBudget(boolean scorerChange) throws Exception {
        var template = suiteBody("qasper", 2);
        var first = batch(template, 17, "1.5");
        var second = batch(template, scorerChange ? 17 : 18, scorerChange ? "1.6" : "1.5");
        var a = write("custodian", "custodian", API + "suites", first, "first");
        assertThat(a.status()).isEqualTo(201);
        String suite = a.body().required("suite_id").textValue();
        var body = studyBody(List.of(UUID.fromString(suite)));
        var original = postAs("owner", "researcher", "studies", body, 201);
        var b = write("custodian", "custodian", API + "suites", second, "next");
        assertThat(b.status()).as(b.body().toString()).isEqualTo(201);
        assertThat(b.body().required("suite_id").textValue()).isEqualTo(suite);
        assertThat(b.body().required("batch_id")).isNotEqualTo(a.body().required("batch_id"));
        assertThat(write("custodian", "custodian", API + "suites", first, "first").body()).isEqualTo(a.body());
        assertThat(write("custodian", "custodian", API + "suites", second, "next").body()).isEqualTo(b.body());
        assertThat(write("custodian", "custodian", API + "suites", second, "first").status()).isEqualTo(409);
        postAs("custodian", "custodian", "suites", second, 409);
        assertThat(count("SELECT count(*) FROM benchmark_suites")).isOne();
        assertThat(count("SELECT count(*) FROM holdout_pools")).isOne();
        assertThat(count("SELECT count(*) FROM suite_members")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM suite_plans")).isEqualTo(12);
        var catalog = exchange("GET", API + "suites", null, headers("owner", "researcher")).body();
        assertThat(catalog.at("/items/0/member_count").asInt()).isEqualTo(2);
        assertThat(catalog.at("/items/0/batch_ids")).containsExactly(a.body().get("batch_id"), b.body().get("batch_id"));
        assertThat(postAs("owner", "researcher", "studies", body, 409).path("code").asText())
                .isEqualTo("PLAN_BATCH_REQUIRED");
        body.putObject("plan_batches").put(suite, randomUUID().toString());
        postAs("owner", "researcher", "studies", body, 409);
        body.putObject("plan_batches").set(suite, b.body().required("batch_id"));
        var newer = register(postAs("owner", "researcher", "studies", body, 201));
        var older = register(original);
        for (var registration : List.of(older, newer)) {
            var expected = registration == older ? a.body() : b.body();
            var selected = jdbc.queryForObject("SELECT batch_id FROM registration_suites WHERE registration_id=?",
                    UUID.class, UUID.fromString(registration.required("registration_id").textValue()));
            assertThat(selected.toString()).isEqualTo(expected.required("batch_id").textValue());
        }
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
        grant(newer, 200);
        var oldStudy = older.remove("study_id").asText();
        postAs("owner", "researcher", "studies/" + oldStudy + "/start", older, 403);
        assertThat(grant(older, 409).path("code").asText()).isEqualTo("QUOTA_EXHAUSTED");
        var id = newer.remove("study_id").asText();
        postAs("owner", "researcher", "studies/" + id + "/start", newer, 202);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isOne();
        assertThat(count("SELECT count(*) FROM job_admissions")).isEqualTo(6);
        assertThat(count("""
                SELECT count(*) FROM job_admissions a JOIN suite_plans p ON a.expected=p.expected
                WHERE p.batch_id<>p.suite_id
                """)).isEqualTo(6);
        assertThatThrownBy(() -> jdbc.update("DELETE FROM suite_plan_batches")).isInstanceOf(DataAccessException.class);
        assertThatThrownBy(() -> jdbc.update("UPDATE suite_plans SET expected='{}'")).isInstanceOf(DataAccessException.class);
    }

    @Test
    void changingTheMembershipOrOriginNeverCreatesAPartialBatchOrConsumesASlot() throws Exception {
        var template = suiteBody("qasper", 2);
        var first = batch(template, 17, "1.5");
        var second = batch(template, 18, "1.5");
        var catalog = postAs("curator", "custodian", "suites", first, 201);
        var study = studyBody(List.of(UUID.fromString(catalog.required("suite_id").textValue())));
        var registration = register(postAs("owner", "researcher", "studies", study, 201));
        var subset = second.deepCopy();
        var selected = subset.putArray("plans");
        second.required("plans").forEach(ref -> {
            if (!ref.path("arm_code").asText().equals("C")) {
                selected.add(ref);
            }
        });
        assertThat(postAs("curator", "custodian", "suites", subset, 409).path("code").asText())
                .isEqualTo("INCOMPLETE_PLAN_BATCH");
        var mixed = second.deepCopy();
        mixed.withArray("plans").set(0, first.at("/plans/0"));
        assertThat(postAs("curator", "custodian", "suites", mixed, 409).path("code").asText())
                .isEqualTo("MIXED_PLAN_BATCH");
        var fixed = suites.get("qasper");
        for (String key : List.of("mapping_digest", "grouping_digest", "family_key", "source_digest", "release_digest")) {
            var drift = fixed.deepCopy();
            drift.withObject("/members/1").put(key, pin(key).substring(7));
            suites.put("qasper", drift);
            postAs("curator", "custodian", "suites", second, 409);
        }
        suites.put("qasper", fixed.deepCopy().put("pool_key", "new-pool"));
        postAs("curator", "custodian", "suites", second, 409);
        suites.put("qasper", fixed.deepCopy().put("manifest_digest", pin("new-manifest").substring(7)));
        postAs("curator", "custodian", "suites", second, 409);
        grant(registration, 409);
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
        assertThat(count("SELECT count(*) FROM registration_decisions")).isZero();
        assertThat(count("SELECT count(*) FROM holdout_pools")).isOne();
        assertThat(count("SELECT count(*) FROM suite_plan_batches")).isOne();
        assertThat(count("SELECT count(*) FROM suite_plans")).isEqualTo(6);
        suites.put("qasper", fixed);
        postAs("curator", "custodian", "suites", second, 201);
        grant(registration, 200);
    }
}
