package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.file.Files;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.UUID;
import java.util.regex.Pattern;
import org.junit.jupiter.api.Test;
import org.springframework.test.context.TestPropertySource;

/** Synthetic QASPER and TAT-QA sources, with real catalog, execution, verification and disclosure handoffs. */
@TestPropertySource(properties = "jobs.diagnostics-enabled=true")
class St024Test extends GovernanceSupport {
    private static final String API = "/api/v1/";
    private static final String OWNER = "researcher-1";

    @Override
    Duration requestTimeout() {
        // Freezing and reading one case each revalidate all 30 runs in the real engine.
        return Duration.ofSeconds(30);
    }

    @Test
    void verifyBothDomainsBeforeDisclosingThePinnedReportAndOneCase() throws Exception {
        var request = startStudy();
        String studyPath = API + "studies/" + request.remove("study_id").asText();
        String run = executeBatch(request);
        progress(studyPath, "SEALED_PROGRESS_ONLY");
        var frozen = write("curator", "custodian", API + "reports", request, "freeze");
        assertThat(frozen.status()).as(frozen.body().toString()).isEqualTo(201);
        assertThat(frozen.body().required("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(frozen.body().toString()).doesNotContain("domains", "case_index", "营业收入");
        String digest = frozen.body().required("report_digest").asText();
        String report = studyPath + "/report";
        String detail = API + "runs/" + run + "/cases/F03-Q02";
        String runProgress = API + "runs/" + run + "/progress";
        assertThat(read(OWNER, runProgress).status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM run_events WHERE case_id IS NOT NULL OR repetition IS NOT NULL"))
                .isZero();
        String absent = pin(randomUUID().toString(), digest);
        denied(OWNER, report, detail, absent);
        var diagnostics = new DiagnosisChecks(this, studyPath, run);
        diagnostics.denied(OWNER, absent);

        var approval = mapper.createObjectNode().put("registration_id", request.required("registration_id").asText())
                .put("subject_id", OWNER).put("report_digest", digest).put("reason", "inspect synthetic report")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        var issued = write("reviewer", "approver", API + "disclosures", approval, "disclose");
        assertThat(issued.status()).as(issued.body().toString()).isEqualTo(201);
        String id = issued.body().required("disclosure_id").asText();
        var history = exchange("GET", API + "registration-history", null, headers("reviewer", "approver"));
        assertThat(history.body().required("items").get(0).required("reports_available").asBoolean()).isTrue();
        assertThat(read("other-researcher", API + "studies").body().required("items").size()).isZero();
        String scope = pin(id, digest);
        denied("other-researcher", report, detail, scope);
        denied(OWNER, report, detail, pin(id, EVIDENCE));
        progress(studyPath, "DISCLOSED");
        var individual = read(OWNER, runProgress + scope);
        assertThat(individual.status()).isEqualTo(200);
        assertThat(individual.body().required("visibility").asText()).isEqualTo("DISCLOSED");
        assertThat(individual.body().required("status").asText()).isEqualTo("COMPLETED");
        assertThat(individual.body().toString()).doesNotContain("F03-Q02", "case_id", "营业收入",
                "approval_status", "can_start", "start_before");
        assertThat(read("another", runProgress + scope).status()).isEqualTo(403);
        assertThat(read(OWNER, runProgress + pin(id, EVIDENCE)).status()).isEqualTo(403);
        var summary = disclosed(report + scope, digest);
        var revenue = disclosed(detail + scope + "&repetition=1", digest);
        checkReport(summary);
        checkRevenue(revenue, run);
        assertThat(read(OWNER, API + "disclosures/" + id + "/export").status()).isEqualTo(403);

        var headers = headers("reviewer", "approver");
        headers.put("If-Match", "\"disclosure-v1\"");
        headers.put("Idempotency-Key", "revoke-disclosure");
        var revoked = exchange("POST", API + "disclosures/" + id + "/revoke",
                mapper.createObjectNode().put("reason", "inspection complete"), headers);
        assertThat(revoked.status()).as(revoked.body().toString()).isEqualTo(200);
        assertThat(revoked.body().required("active").asBoolean()).isFalse();
        denied(OWNER, report, detail, scope);
        assertThat(read(OWNER, runProgress + scope).status()).isEqualTo(403);
        assertThat(read(OWNER, API + "runs/" + run + "/events" + scope + "&after="
                + individual.body().required("cursor").asText()).status()).isEqualTo(403);
        progress(studyPath, "SEALED_PROGRESS_ONLY");
        assertThat(count("SELECT count(*) FROM disclosure_redemptions")).isEqualTo(2);

        approval.put("subject_id", "another");
        var shared = write("reviewer", "approver", API + "disclosures", approval, "share");
        assertThat(shared.status()).isEqualTo(201);
        var references = read("another", API + "studies").body().required("items");
        assertThat(references.size()).isOne();
        assertThat(references.get(0).required("owned").asBoolean()).isFalse();
        assertThat(references.get(0).size()).isEqualTo(2);
        assertThat(read("another", studyPath).status()).isEqualTo(404);
        assertThat(read("another", studyPath + "/preview").status()).isEqualTo(404);
        assertThat(read("another", studyPath + "/events").status()).isEqualTo(403);
        String grant = shared.body().required("disclosure_id").asText();
        assertThat(read("another", report + pin(grant, digest)).status()).isEqualTo(200);
        String paired = diagnostics.verify(OWNER, pin(grant, digest), summary, revenue);
        diagnostics.verifyMcp(summary, grant, paired, "active");
        headers.put("Idempotency-Key", "stop-sharing");
        assertThat(exchange("POST", API + "disclosures/" + grant + "/revoke",
                mapper.createObjectNode().put("reason", "shared review ended"), headers).status()).isEqualTo(200);
        assertThat(read("another", API + "studies").body().required("items").size()).isZero();
        assertThat(read("another", report + pin(grant, digest)).status()).isEqualTo(403);
        diagnostics.denied("another", pin(grant, digest));
        diagnostics.verifyMcp(summary, grant, paired, "revoked");
    }

    private ObjectNode startStudy() throws Exception {
        ENGINE.stop();
        Files.writeString(home.resolve("prepare-st024"), "");
        ENGINE.start(home, port);
        var ids = new ArrayList<UUID>();
        for (var request : mapper.readTree(home.resolve("st024.json").toFile())) {
            var catalog = write("curator", "custodian", API + "suites", request, randomUUID().toString());
            assertThat(catalog.status()).as(catalog.body().toString()).isEqualTo(201);
            ids.add(UUID.fromString(catalog.body().required("suite_id").asText()));
        }
        assertThat(ids).hasSize(2);
        var registered = registerStudy(OWNER, ids);
        var request = registered.deepCopy();
        String study = request.remove("study_id").asText();
        var approval = request.deepCopy().put("reason", "synthetic rehearsal")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        var approved = write("reviewer", "approver", API + "grants", approval, "approve");
        assertThat(approved.status()).as(approved.body().toString()).isEqualTo(200);
        assertThat(approved.body().required("grant_ids")).hasSize(2);
        assertThat(count("SELECT count(*) FROM grant_arms")).isEqualTo(6);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        var started = write(OWNER, "researcher", API + "studies/" + study + "/start", request, "start");
        assertThat(started.status()).as(started.body().toString()).isEqualTo(202);
        assertThat(started.body().required("run_count").asInt()).isEqualTo(30);
        return registered;
    }

    private String executeBatch(ObjectNode request) throws Exception {
        var rows = jdbc.queryForList("""
                SELECT j.job_id, split_part(a.expected #>> '{case_ids,0}', '-', 1) || '-' || arm_code AS experiment_id
                FROM eval_jobs j JOIN job_admissions a USING(admission_id) JOIN study_arms r ON r.arm_id=j.arm_id
                ORDER BY j.created_at,j.job_id
                """);
        assertThat(rows).hasSize(30);
        var byExperiment = new HashMap<String, UUID>();
        int builds = 0;
        long warmups = 0;
        for (var row : rows) {
            if (byExperiment.size() == 29) {
                var early = write("curator", "custodian", API + "reports", request, "early");
                assertThat(early.status()).as(early.body().toString()).isEqualTo(409);
                assertThat(early.body().toString()).contains("BATCH_INCOMPLETE");
                assertThat(count("SELECT count(*) FROM study_reports")).isZero();
            }
            String experiment = row.get("experiment_id").toString();
            UUID job = (UUID) row.get("job_id");
            byExperiment.put(experiment, job);
            dispatch(job);
            expect(job, "COMPLETED");
            var calls = queries(job);
            assertThat(calls).as(experiment).hasSize(12);
            long warmupCount = calls.stream().filter(id -> id.startsWith("__rag_eval_warmup_")).count();
            assertThat(warmupCount).as(experiment).isEqualTo(2);
            warmups += warmupCount;
            int buildCount = files(run(job), "built").size();
            assertThat(buildCount).as(experiment).isEqualTo(experiment.endsWith("-B") ? 0 : 2);
            builds += buildCount;
        }
        assertThat(warmups).isEqualTo(60);
        assertThat(builds).isEqualTo(40);
        assertThat(count("SELECT count(*) FROM eval_runs WHERE verified_at IS NOT NULL AND record_state='completed'"))
                .isEqualTo(30);
        assertThat(count("SELECT count(*) FROM eval_case_checkpoints WHERE status='VERIFIED'")).isEqualTo(300);
        assertThat(count("SELECT count(*) FROM verified_studies")).isOne();
        for (String domain : List.of("P", "F")) {
            for (int number = 1; number <= 5; number++) {
                String doc = domain + "0" + number;
                checkSnapshots(byExperiment.get(doc + "-A"), byExperiment.get(doc + "-B"), byExperiment.get(doc + "-C"));
            }
        }
        String run = runId(byExperiment.get("F03-A"));
        ENGINE.verify(home, run);
        return run;
    }

    private void checkSnapshots(UUID a, UUID b, UUID c) throws Exception {
        var source = artifact(a).required("ingestion_receipts");
        var mounted = artifact(b).required("ingestion_receipts");
        var independent = artifact(c).required("ingestion_receipts");
        for (var receipts : List.of(source, mounted, independent)) {
            assertThat(receipts).hasSize(2);
        }
        for (int i = 0; i < 2; i++) {
            var index = source.get(i).required("index_artifact_digest");
            assertThat(mounted.get(i).required("index_artifact_digest")).isEqualTo(index);
            assertThat(independent.get(i).required("index_artifact_digest")).isNotEqualTo(index);
            var details = mounted.get(i).required("details");
            assertThat(details.required("preparation_mode").asText()).isEqualTo("snapshot_mount");
            assertThat(details.required("source_run_id").asText()).isEqualTo(runId(a));
            assertThat(details.required("source_round").asInt()).isEqualTo(i + 1);
            assertThat(details.required("source_receipt_digest")).isEqualTo(source.get(i).required("receipt_digest"));
        }
    }

    private static String pin(String id, String digest) {
        return "?disclosure_id=" + id + "&report_digest=" + digest;
    }

    private Exchange read(String principal, String path) throws Exception {
        return exchange("GET", path, null, headers(principal, "researcher"));
    }

    private void progress(String path, String visibility) throws Exception {
        var progress = read(OWNER, path).body();
        assertThat(progress.required("visibility").asText()).isEqualTo(visibility);
        assertThat(progress.required("completed").asInt()).isEqualTo(300);
        assertThat(progress.size()).isEqualTo(10);
        assertThat(progress.required("approval_status").asText()).isEqualTo("APPROVED");
        assertThat(progress.required("can_start").booleanValue()).isFalse();
        assertThat(progress.required("subscription_allowed").isBoolean()).isTrue();
    }

    private void denied(String principal, String report, String detail, String scope) throws Exception {
        for (String path : List.of(report + scope, detail + scope + "&repetition=1")) {
            var response = read(principal, path);
            assertThat(response.status()).as(path).isEqualTo(403);
            assertThat(response.body().toString()).doesNotContain("domains", "case_index", "营业收入", "25%",
                    "ST024-PRIVATE-DOC-");
        }
    }

    private JsonNode disclosed(String path, String digest) throws Exception {
        var response = read(OWNER, path);
        assertThat(response.status()).as(response.body().toString()).isEqualTo(200);
        assertThat(response.header("Cache-Control")).isEqualTo("no-store");
        var body = response.body();
        assertThat(body.required("visibility").asText()).isEqualTo("DISCLOSED");
        assertThat(body.required("report_digest").asText()).isEqualTo(digest);
        assertThat(body.toString()).doesNotContain("ST024-PRIVATE-DOC-", "gold_answer", "canonical_answer",
                "original_docx", "scoring_rubric", "prompt_trace");
        return body;
    }

    private void checkReport(JsonNode report) {
        assertThat(report.required("classification").asText()).isEqualTo("EXPLORATORY");
        assertThat(report.required("case_index")).hasSize(300);
        assertThat(report.required("version").asText()).isEqualTo("managed-report/4");
        assertThat(report.at("/inference/data_kind").asText()).isEqualTo("SYNTHETIC");
        assertThat(report.at("/inference/effect").asText()).isEqualTo("NOT_ESTABLISHED");
        assertThat(report.required("metering_complete").asBoolean()).isFalse();
        var domains = report.required("domains");
        assertThat(domains).extracting(domain -> domain.required("domain").asText()).containsExactly("qasper", "tatqa");
        for (var domain : domains) {
            assertThat(domain.required("documents").asInt()).isEqualTo(5);
            assertThat(domain.required("document_results")).hasSize(5);
            assertThat(domain.at("/inference/status").asText()).isEqualTo("DESCRIPTIVE");
            assertThat(domain.at("/inference/reasons").toString()).contains("SYNTHETIC", "INSUFFICIENT_DOCUMENTS");
            assertThat(domain.at("/inference/adjusted_p_value").isNull()).isTrue();
            assertThat(domain.at("/attribution/paired").intValue()).isEqualTo(50);
            assertThat(domain.at("/attribution/stages")).hasSize(3);
            var arms = domain.required("arms");
            assertThat(arms).extracting(arm -> arm.required("arm_code").asText()).containsExactly("A", "B", "C");
            for (var arm : arms) {
                assertThat(arm.required("answerable").asInt()).isEqualTo(50);
                assertThat(arm.at("/answer_support/coverage/judged").intValue()).isZero();
                assertThat(arm.at("/answer_support/coverage/supported_rate").isNull()).isTrue();
                assertThat(arm.at("/answer_support/counts/not_reviewed").intValue()).isEqualTo(50);
                assertThat(arm.required("tokens_per_query").isNull()).isTrue();
            }
        }
    }

    private void checkRevenue(JsonNode detail, String run) {
        assertThat(detail.required("run_id").asText()).isEqualTo(run);
        assertThat(detail.required("stages")).hasSize(3);
        assertThat(detail.at("/comparison/shared_index_verified").asBoolean()).isTrue();
        assertThat(detail.at("/comparison/stages")).hasSize(3);
        assertThat(detail.required("case_id").asText()).isEqualTo("F03-Q02");
        assertThat(detail.required("repetition").asInt()).isOne();
        assertThat(detail.required("domain").asText()).isEqualTo("tatqa");
        assertThat(detail.required("arm_code").asText()).isEqualTo("A");
        assertThat(detail.required("question").asText()).isEqualTo("F03 的营业收入由上年到今年增长了百分之几？");
        String snippet = detail.required("evidence").required(0).required("snippet").asText();
        var row = Pattern.compile("上年\\s+今年\\s+营业收入\\s+(\\d+)\\s+(\\d+)").matcher(snippet);
        assertThat(row.find()).as("same-round revenue cells in %s", snippet).isTrue();
        int previous = Integer.parseInt(row.group(1));
        int current = Integer.parseInt(row.group(2));
        assertThat(previous).isEqualTo(120);
        assertThat(current).isEqualTo(150);
        int growth = (current - previous) * 100 / previous;
        assertThat(growth).isEqualTo(25);
        assertThat(detail.required("answer").asText()).contains(growth + "%");
    }
}
