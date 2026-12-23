package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.Mockito.doAnswer;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

/** Opt-in, dispatch disabled. Exercise real HTTP, Postgres and grant gates with a synthetic plan supplier. */
class StudyCapacityIT extends GovernanceSupport {
    private static final int PER_DOMAIN = 5110;
    private static final int JOBS_IN_BATCH = PER_DOMAIN * 2 * 2;

    @Override
    Duration requestTimeout() {
        return Duration.ofMinutes(5);
    }

    @Override
    ObjectNode suiteBody(String key, int documents) {
        var catalog = super.suiteBody(key, documents);
        var original = catalog.remove("plans");
        var references = catalog.putArray("plans");
        for (var ref : original) {
            if (ref.required("arm_code").asText().equals("C")) {
                plans.remove(ref.required("experiment_id").asText());
            } else {
                references.add(ref);
            }
        }
        for (var ref : references) {
            var plan = plans.get(ref.required("experiment_id").asText());
            plan.put("repetitions", 1);
            plan.withObject("/suite_binding").put("plan_count", 2 * documents);
            plan.withObject("/primary_scope").put("answerable_cases", 1);
            plan.putArray("case_ids").add("question");
        }
        return catalog;
    }

    @Override
    ObjectNode studyBody(List<UUID> suites) throws Exception {
        var body = super.studyBody(suites);
        body.putArray("arm_codes").add("A").add("B");
        return body;
    }

    @Test
    void lateConflictOnFirstDomainBlocksSecondChunkBeforeSpendingQuota() throws Exception {
        var registration = registerStudy("owner", List.of(createSuite("papers", 1024), createSuite("finance", 1024)));
        registration.remove("study_id");
        var approval = registration.put("reason", "synthetic conflict check")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        var consulted = new CopyOnWriteArrayList<List<String>>();
        var domains = new CopyOnWriteArrayList<String>();
        doAnswer(call -> {
            List<String> ids = call.getArgument(0);
            List<String> pins = call.getArgument(1);
            consulted.add(pins);
            String domain = plans.get(ids.getFirst()).at("/suite_binding/manifest_digest").asText();
            domains.add(domain);
            if (consulted.size() == 2 && pins.contains(domains.getFirst())) {
                // The first domain became ineligible after its plans were sent.
                throw new GatewayException(409, "ENGINE_REJECTED");
            }
            return ids.stream().map(id -> plans.get(id).deepCopy()).toList();
        }).when(stubPython).resolveBatch(anyList(), anyList());
        var decision = write("reviewer", "approver", "/api/v1/grants", approval, "late-conflict");
        assertThat(domains).hasSize(2).doesNotHaveDuplicates();
        assertThat(consulted).hasSize(2).allSatisfy(pins -> assertThat(pins).containsExactlyInAnyOrderElementsOf(domains));
        assertThat(decision.status()).isEqualTo(409);
        assertThat(count("SELECT count(*) FROM registration_decisions")).isZero();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isZero();
        assertThat(count("SELECT count(*) FROM grant_arms")).isZero();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void registerApproveAndQueueBothDomains(boolean analyzed) throws Exception {
        long begin = System.nanoTime();
        var suites = List.of(createSuite("papers", PER_DOMAIN), createSuite("finance", PER_DOMAIN));
        long published = System.nanoTime();
        var registration = registerStudy("owner", suites);
        String path = "/api/v1/studies/" + registration.remove("study_id").asText() + "/start";
        long registered = System.nanoTime();
        var approval = registration.deepCopy().put("reason", "synthetic capacity test")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        var decision = write("reviewer", "approver", "/api/v1/grants", approval, "approve-capacity");
        assertThat(decision.status()).as(decision.body().toString()).isEqualTo(200);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        // Simulate autovacuum updating estimates before these rows exist.
        // The launch transaction must not rely on a lucky self-join plan.
        if (analyzed) {
            jdbc.execute("ANALYZE job_admissions, eval_jobs, suite_plans, study_arms");
        }
        long approved = System.nanoTime();
        var started = write("owner", "researcher", path, registration, "launch-capacity");
        assertThat(started.status()).as(started.body().toString()).isEqualTo(202);
        assertThat(started.body().path("run_count").intValue()).isEqualTo(JOBS_IN_BATCH);
        long queued = System.nanoTime();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM job_admissions")).isEqualTo(JOBS_IN_BATCH);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED' AND total=1 AND completed=0"))
                .isEqualTo(JOBS_IN_BATCH);
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='QUEUED' AND total=? AND completed=0",
                JOBS_IN_BATCH)).isEqualTo(JOBS_IN_BATCH);
        assertThat(count("SELECT count(*) FROM study_event_cursors WHERE progress_seq=1 AND event_seq=?",
                JOBS_IN_BATCH)).isOne();
        assertThat(count("""
                SELECT count(*) FROM eval_jobs j JOIN eval_jobs s
                    ON s.job_id=(j.execution_policy#>>'{index_snapshot,source_job_id}')::uuid
                WHERE j.job_id<>s.job_id AND j.member_id=s.member_id AND j.grant_id=s.grant_id
                    AND s.created_at <= j.created_at
                """)).isEqualTo(JOBS_IN_BATCH / 2);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger")).isZero();
        System.out.printf("study capacity analyzed=%b perDomain=%d jobs=%d catalogMs=%d registerMs=%d approveMs=%d startMs=%d%n",
                analyzed, PER_DOMAIN, JOBS_IN_BATCH, (published - begin) / 1_000_000, (registered - published) / 1_000_000,
                (approved - registered) / 1_000_000, (queued - approved) / 1_000_000);
    }
}
