package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.Mockito.doAnswer;

import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.time.Duration;
import java.time.Instant;
import java.util.HashSet;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;

/** Opt-in, dispatch disabled. Exercise real HTTP, Postgres and grant gates with a synthetic plan supplier. */
class StudyCapacityIT extends GovernanceSupport {
    private static final String API = "/api/v1/";
    private int questions = 1;

    @Override
    void setupEngine() throws Exception {
        // The synthetic catalog needs no engine. Start the report fixture
        // with this invocation's case count after the batch is queued.
        ENGINE.stop();
    }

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
            plan.withObject("/primary_scope").put("answerable_cases", questions);
            var ids = plan.putArray("case_ids");
            for (int i = 1; i <= questions; i++) {
                ids.add("question" + i);
            }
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
    @CsvSource({"5110,1,false", "6000,5,true"})
    void registerQueueFreezeAndDiscloseBothDomains(int perDomain, int cases, boolean analyzed) throws Exception {
        questions = cases;
        int jobs = perDomain * 2 * 2;
        var registered = launch(perDomain, jobs, analyzed);
        completeSyntheticRows(jobs);
        ENGINE.startReportFixture(home, port, questions);
        checkDelivery(registered, perDomain, jobs);
    }

    private ObjectNode launch(int perDomain, int jobs, boolean analyzed) throws Exception {
        String analyze = "ANALYZE job_admissions, eval_jobs, suite_plans, study_arms";
        if (!analyzed) {
            jdbc.execute(analyze);
        }
        long begin = System.nanoTime();
        var suites = List.of(createSuite("papers", perDomain), createSuite("finance", perDomain));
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
            jdbc.execute(analyze);
        }
        long approved = System.nanoTime();
        var started = write("owner", "researcher", path, registration, "launch-capacity");
        assertThat(started.status()).as(started.body().toString()).isEqualTo(202);
        assertThat(started.body().path("run_count").intValue()).isEqualTo(jobs);
        long queued = System.nanoTime();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM job_admissions")).isEqualTo(jobs);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED' AND total=? AND completed=0", questions))
                .isEqualTo(jobs);
        assertThat(count("SELECT count(*) FROM run_events WHERE event_type='QUEUED' AND total=? AND completed=0",
                jobs * questions)).isEqualTo(jobs);
        assertThat(count("SELECT count(*) FROM study_event_cursors WHERE progress_seq=1 AND event_seq=?",
                jobs)).isOne();
        assertThat(count("""
                SELECT count(*) FROM eval_jobs j JOIN eval_jobs s
                    ON s.job_id=(j.execution_policy#>>'{index_snapshot,source_job_id}')::uuid
                WHERE j.job_id<>s.job_id AND j.member_id=s.member_id AND j.grant_id=s.grant_id
                    AND s.created_at <= j.created_at
                """)).isEqualTo(jobs / 2);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger")).isZero();
        System.out.printf("study capacity analyzed=%b perDomain=%d jobs=%d catalogMs=%d registerMs=%d approveMs=%d startMs=%d%n",
                analyzed, perDomain, jobs, (published - begin) / 1_000_000, (registered - published) / 1_000_000,
                (approved - registered) / 1_000_000, (queued - approved) / 1_000_000);
        return registration;
    }

    private void completeSyntheticRows(int jobs) {
        // ST-024 exercises real dispatch. This load test substitutes only the completed
        // executions and decisions, leaving the registration and report routes intact.
        assertThat(jdbc.update("""
                INSERT INTO eval_runs(job_id, run_id, record_ref, record_state, artifact_ref, artifact_digest, verified_at)
                SELECT job_id,replace(job_id::text,'-',''),'synthetic','completed','mock',plan_digest,clock_timestamp()
                FROM eval_jobs
                """)).isEqualTo(jobs);
        assertThat(jdbc.update("""
                INSERT INTO eval_case_checkpoints(run_pk, repetition, case_id, seed, attempt_id, lease_epoch,
                    binding_digest, status, receipt_ref, receipt_digest)
                SELECT run_pk,1,'question'||n,17,gen_random_uuid(),1,artifact_digest,'VERIFIED','mock',artifact_digest
                FROM eval_runs CROSS JOIN generate_series(1,?) AS n
                """, questions)).isEqualTo(jobs * questions);
        assertThat(jdbc.update("UPDATE eval_jobs SET status='COMPLETED', completed=total")).isEqualTo(jobs);
    }

    private ObjectNode freeze(ObjectNode registration, String key) throws Exception {
        var result = write("curator", "custodian", API + "reports", registration, key);
        assertThat(result.status()).as(result.body().toString()).isEqualTo(201);
        assertThat(result.body().path("classification").asText()).isEqualTo("EXPLORATORY");
        return (ObjectNode) result.body();
    }

    private Exchange read(String path) throws Exception {
        return exchange("GET", path, null, headers("owner", "researcher"));
    }

    private void checkDelivery(ObjectNode registration, int perDomain, int jobs) throws Exception {
        var frozen = freeze(registration, "freeze");
        assertThat(freeze(registration, "freeze")).isEqualTo(frozen);
        assertThat(freeze(registration, "second-key")).isEqualTo(frozen);
        var pin = frozen.required("report_digest").asText();
        String disclosures = API + "disclosures";
        var request = mapper.createObjectNode().put("subject_id", "owner").put("report_digest", pin)
                .put("reason", "allow synthetic report").put("expires_at", Instant.now().plusSeconds(900).toString());
        request.set("registration_id", registration.required("registration_id"));
        var granted = write("reviewer", "approver", disclosures, request, "allow");
        assertThat(granted.status()).as(granted.body().toString()).isEqualTo(201);
        String disclosure = granted.body().required("disclosure_id").asText();
        String access = "?disclosure_id=" + disclosure + "&report_digest=";
        String url = API + "studies/" + frozen.required("study_id").asText() + "/report" + access;
        assertThat(exchange("GET", url + pin, null, headers("stranger", "researcher")).status()).isEqualTo(403);
        assertThat(read(url + "sha256:" + "0".repeat(64)).status()).isEqualTo(403);

        var result = read(url + pin);
        assertThat(result.status()).isEqualTo(200);
        assertThat(result.header("Cache-Control")).isEqualTo("no-store");
        var report = result.body();
        assertThat(report.required("report_digest").asText()).isEqualTo(pin);
        assertThat(report.required("visibility").asText()).isEqualTo("DISCLOSED");
        assertThat(report.required("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(report.required("domains")).hasSize(2);
        for (var domain : report.required("domains")) {
            assertThat(domain.required("document_results")).hasSize(perDomain);
            assertThat(domain.required("planned").intValue()).isEqualTo(perDomain * questions);
            assertThat(domain.required("paired").intValue()).isEqualTo(perDomain * questions);
            assertThat(domain.required("missing").intValue()).isZero();
            assertThat(domain.required("wins").intValue()).isEqualTo(((perDomain + 13) / 14) * questions);
        }
        var index = report.required("case_index");
        assertThat(index).hasSize(jobs * questions);
        var coordinates = new HashSet<String>();
        for (var row : index) {
            assertThat(row.required("repetition").intValue()).isOne();
            assertThat(coordinates.add(row.required("run_id").asText() + ":" + row.required("case_id").asText())).isTrue();
        }
        assertThat(coordinates).isEqualTo(new HashSet<>(jdbc.queryForList("""
                SELECT run_id||':'||case_id FROM eval_runs JOIN eval_case_checkpoints USING(run_pk)
                """, String.class)));
        int bytes = mapper.writeValueAsBytes(report).length;
        assertThat(bytes).isGreaterThan(4 * 1024 * 1024);
        System.out.printf("disclosed bytes=%d cases=%d%n", bytes, coordinates.size());
        assertThat(read(url + pin).body()).isEqualTo(report);
        var last = index.get(index.size() - 1);
        var inspect = API + "runs/" + last.required("run_id").asText() + "/cases/"
                + last.required("case_id").asText() + access + pin + "&repetition=1";
        var detail = read(inspect);
        assertThat(detail.status()).isEqualTo(200);
        for (var key : List.of("domain", "arm_code", "case_id", "run_id", "repetition")) {
            assertThat(detail.body().required(key)).isEqualTo(last.required(key));
        }

        String resource = disclosures + "/" + disclosure;
        var reviewer = headers("reviewer", "approver");
        var current = exchange("GET", resource, null, reviewer);
        reviewer.put("If-Match", current.header("ETag"));
        reviewer.put("Idempotency-Key", "revoke");
        assertThat(exchange("POST", resource + "/revoke",
                mapper.createObjectNode().put("reason", "end synthetic check"), reviewer).status()).isEqualTo(200);
        assertThat(read(url + pin).status()).isEqualTo(403);
        assertThat(read(inspect).status()).isEqualTo(403);
        var audit = exchange("GET", API + "audit-logs?registration_id="
                + registration.required("registration_id").asText(), null, headers("reviewer", "approver"));
        assertThat(audit.status()).isEqualTo(200);
        assertThat(audit.body().toString()).contains("report.freeze", "disclosure.approve", "disclosure.redeem",
                "report.read", "case.read", "disclosure.revoke", pin).doesNotContain("Mock research question", "gold");
        assertThat(count("SELECT count(*) FROM disclosure_requests")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM disclosure_redemptions")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='disclosure.redeem' AND decision='ALLOW'")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM study_reports")).isOne();
        assertThat(count("SELECT count(*) FROM eval_jobs")).isEqualTo(jobs);
        assertThat(count("SELECT count(*) FROM llm_usage_ledger")).isZero();
    }
}
