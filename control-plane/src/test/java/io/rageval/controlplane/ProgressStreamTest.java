package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.clearInvocations;
import static org.mockito.Mockito.doReturn;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.BooleanNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.micrometer.core.instrument.MeterRegistry;
import io.rageval.controlplane.gateway.CanonicalJson;
import java.io.IOException;
import java.security.MessageDigest;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;
import org.junit.jupiter.api.extension.ExtendWith;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.test.context.TestPropertySource;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;
import org.springframework.transaction.support.TransactionTemplate;

@Timeout(50)
@TestPropertySource(properties = {"jobs.progress-poll-ms=100", "jobs.progress-heartbeat-ms=250",
        "jobs.progress-window=16", "jobs.governance-enabled=true"})
@ExtendWith(OutputCaptureExtension.class)
class ProgressStreamTest extends GovernanceSupport {
    private static final String API = "/api/v1/";
    private static final String OWNER = "researcher-1";
    private static final String ROLE = "researcher";
    private static final String CHANNEL = "rag-eval:progress:v1";
    private final OkHttpClient http = new OkHttpClient.Builder().readTimeout(Duration.ofSeconds(6)).build();
    @MockitoSpyBean StringRedisTemplate hints;
    @Autowired MeterRegistry metrics;
    @Autowired TransactionTemplate transactions;

    private Response open(String path, Map<String, String> headers) throws IOException {
        var request = new Request.Builder().url("http://127.0.0.1:" + port + path).header("Accept", "text/event-stream");
        headers.forEach(request::header);
        return http.newCall(request.build()).execute();
    }

    private String path(UUID job) {
        return API + "runs/" + runId(job);
    }

    private JsonNode snapshot(String path) throws Exception {
        var reply = exchange("GET", path, null, headers(OWNER, ROLE));
        assertThat(reply.status()).as(reply.body().toString()).isEqualTo(200);
        return reply.body();
    }

    private record Frame(String id, String event, JsonNode payload) {}

    private Frame next(Response stream) throws Exception {
        var source = stream.body().source();
        String id = null;
        String event = null;
        JsonNode payload = null;
        for (String line; (line = source.readUtf8Line()) != null;) {
            if (line.isBlank()) {
                if (event == null) {
                    continue;
                }
                assertThat(payload.required("cursor").asText()).isEqualTo(id);
                assertThat(payload.required("schema_version").intValue()).isOne();
                return new Frame(id, event, payload);
            } else if (line.startsWith("id:")) {
                id = line.substring(3).strip();
            } else if (line.startsWith("event:")) {
                event = line.substring(6).strip();
            } else if (line.startsWith("data:")) {
                payload = mapper.readTree(line.substring(5));
            } else {
                assertThat(line).isEqualTo(":heartbeat");
            }
        }
        return null;
    }

    @Test
    void disconnectReplayIsMonotonicEvenWithoutPubSubAndIncludesThrottling() throws Exception {
        doReturn(0L).when(hints).convertAndSend(eq(CHANNEL), anyString());
        UUID job = submit(admit("throttle"));
        String path = path(job) + "/events";
        var owner = headers(OWNER, ROLE);
        String cursor;
        try (var first = open(path, owner)) {
            assertThat(first.code()).isEqualTo(200);
            assertThat(first.header("Cache-Control")).isEqualTo("no-store");
            assertThat(first.header("X-Accel-Buffering")).isEqualTo("no");
            var frame = next(first);
            assertThat(frame.payload()).isEqualTo(snapshot(path(job) + "/progress"));
            assertThat(frame.payload().has("subscription_allowed")).isFalse();
            assertThat(frame.payload().has("approval_status")).isFalse();
            assertThat(frame.payload().has("can_start")).isFalse();
            cursor = frame.id();
            assertThat(first.body().source().readUtf8Line()).isEqualTo(":heartbeat");
        }
        owner.put("Last-Event-ID", cursor);
        var frames = new ArrayList<Frame>();
        try (var stream = open(path + "?after=stale", owner)) {
            assertThat(stream.code()).isEqualTo(200);
            dispatch(job);
            for (Frame frame; (frame = next(stream)) != null;) {
                frames.add(frame);
            }
        }
        expect(job, "COMPLETED");
        assertThat(frames).extracting(Frame::id).isSorted().doesNotHaveDuplicates().doesNotContain(cursor);
        assertThat(frames).extracting(frame -> frame.payload().required("completed").asInt()).isSorted();
        assertThat(frames).extracting(frame -> frame.payload().required("transition").asText())
                .containsSubsequence("PREPARING", "RUNNING", "VERIFIED", "THROTTLED", "VERIFIED",
                        "PUBLISHING", "COMPLETED");
        assertThat(frames.stream().filter(frame -> frame.payload().has("case_id"))).hasSize(2);
        var last = frames.getLast();
        assertThat(last.event()).isEqualTo("terminal");
        var snapshot = snapshot(path(job) + "/progress");
        assertThat(last.id()).isEqualTo(snapshot.required("cursor").asText());
        assertThat(snapshot.required("completed").intValue()).isEqualTo(2);
        owner.put("Last-Event-ID", last.id());
        try (var ended = open(path, owner)) {
            assertThat(ended.code()).isEqualTo(204);
        }
    }

    @Test
    void reconnectReplaysPersistedReceiptRecoveryWithoutRepeatingTheQuestion() throws Exception {
        UUID job = submit(admit("one"));
        String cursor = snapshot(path(job) + "/progress").required("cursor").asText();
        interrupt(job, "receipt", 1);
        expire(job);
        ENGINE.start(home, port);
        dispatch(job);
        expect(job, "COMPLETED");
        try (var response = open(path(job) + "/events?after=" + cursor, headers(OWNER, ROLE))) {
            var transitions = new ArrayList<String>();
            for (Frame frame; (frame = next(response)) != null;) {
                transitions.add(frame.payload().required("transition").asText());
            }
            assertThat(transitions).containsSubsequence("INTERRUPTED", "RECOVERING", "VERIFIED", "COMPLETED");
            assertThat(transitions).containsOnlyOnce("VERIFIED");
        }
        assertThat(queries(job)).hasSize(1);
        await().atMost(Duration.ofSeconds(3)).untilAsserted(() ->
                verify(hints, org.mockito.Mockito.atLeastOnce()).convertAndSend(CHANNEL, job.toString()));
    }

    @Test
    void committedTransitionPublishesOnlyALookupHintAndWakesASubscriber() throws Exception {
        UUID job = submit(admit("one"));
        var wakeups = metrics.counter("rag.progress.wakeups");
        try (var response = open(path(job) + "/events", headers(OWNER, ROLE))) {
            assertThat(next(response).payload().required("status").asText()).isEqualTo("QUEUED");
            double before = wakeups.count();
            assertThat(jobs.claim("preparer", 1)).isPresent();
            assertThat(next(response).payload().required("status").asText()).isEqualTo("PREPARING");
            await().atMost(Duration.ofSeconds(3)).until(() -> wakeups.count() > before);
        }
    }

    @Test
    void expiredAndCrossRunCursorsCannotRecoverRawHistory() throws Exception {
        UUID job = submit(admit("one"));
        String cursor = snapshot(path(job) + "/progress").required("cursor").asText();
        for (int i = 0; i < 9; i++) {
            var lease = jobs.claim("expire", 1).orElseThrow();
            assertThat(lease.leaseEpoch()).isEqualTo(i + 1);
            jobs.bind(lease, runId(job));
            expire(job);
            jobs.sweep();
        }
        try (var response = open(path(job) + "/events?after=" + cursor, headers(OWNER, ROLE))) {
            var frame = next(response);
            assertThat(frame.event()).isEqualTo("reset");
            assertThat(frame.payload()).isEqualTo(snapshot(path(job) + "/progress"));
            assertThat(next(response)).isNull();
        }
        var other = submit(admit("A"));
        try (var wrong = open(path(other) + "/events?after=" + cursor, headers(OWNER, ROLE));
             var tamper = open(path(job) + "/events?after=" + cursor + "0", headers(OWNER, ROLE));
             var outsider = open(path(job) + "/events", headers("other", ROLE));
             var anonymous = open(path(job) + "/events", Map.of())) {
            assertThat(wrong.code()).isEqualTo(403);
            assertThat(tamper.code()).isEqualTo(403);
            assertThat(outsider.code()).isEqualTo(403);
            assertThat(anonymous.code()).isEqualTo(401);
        }
    }

    @ParameterizedTest
    @CsvSource({
            "inference,INVALID_INFERENCE_PLAN,422", "protocol,PROTOCOL_DRIFT,409",
            "query,UNSUPPORTED_REGISTRATION,409", "families,INVALID_PRIMARY_SCOPE,409", "cases,INVALID_PRIMARY_SCOPE,409",
            "absentPolicy,INVALID_POLICY,422", "missingCaseIds,INVALID_PLAN,422", "noShare,INVALID_POLICY,422",
            "swapped,INVALID_PRIMARY_SCOPE,409", "otherRules,INFERENCE_FAMILY_MISMATCH,422",
            "crossArm,UNPAIRED_PLAN,409", "changedQuery,UNPAIRED_PLAN,409", "privatePolicy,INVALID_POLICY,422",
            "mixed,MATERIAL_KIND_MISMATCH,409", "policyDrift,INVALID_POLICY,422", "sharing,INVALID_POLICY,422",
            "missingArm,INCOMPLETE_MATRIX,409", "queryTotal,CONFIG_DRIFT,409", "malformedTotal,CONFIG_DRIFT,409",
            "classification,CONFIG_DRIFT,409", "missingPlanRef,INVALID_REQUEST,422",
            "binding,SUITE_BINDING_DRIFT,409", "batch,SUITE_BINDING_DRIFT,409",
            "duplicateReference,INVALID_PLAN_REFERENCE,422", "hugeTotal,CONFIG_DRIFT,409",
            "negativeTotal,CONFIG_DRIFT,409", "overTotal,CONFIG_DRIFT,409",
            "policyMismatch,INVALID_POLICY,422", "nullAnalysis,INVALID_POLICY,422",
            "missingSharedMetric,INVALID_ANALYSIS,422", "tooManyFamilies,REPORT_CAPACITY_EXCEEDED,422"
    })
    void aHistoricalDecisionRemainsVisibleButCannotAuthorizeAnIncompatiblePlan(
            String legacy, String failure, int status) throws Exception {
        String digest = historicalApproval(legacy);
        String code = switch (failure) {
            case "INVALID_PLAN", "INVALID_POLICY", "UNPAIRED_PLAN", "MATERIAL_KIND_MISMATCH",
                    "INVALID_REQUEST", "SUITE_BINDING_DRIFT", "INVALID_PLAN_REFERENCE" -> "UNSUPPORTED_REGISTRATION";
            default -> failure;
        };
        clearInvocations(stubPython);
        String path = API + "studies/" + study;
        // Open the stream first, with no preceding preview to prime the local plan check.
        JsonNode progress;
        try (var stream = open(path + "/events", headers(OWNER, ROLE))) {
            assertThat(stream.code()).isEqualTo(200);
            progress = next(stream).payload();
            assertThat(progress.required("total").longValue()).isBetween(0L, 120_000L);
            if (legacy.endsWith("Total")) {
                assertThat(progress.required("total").longValue()).isZero();
            }
            assertThat(snapshot(path)).isEqualTo(progress);
            assertThat(stream.body().source().readUtf8Line()).isEqualTo(":heartbeat");
        }
        var preview = snapshot(path + "/preview");
        assertThat(preview.at("/comparison/conflict").asText()).isEqualTo(code);
        assertThat(preview.has("analysis")).isFalse();
        assertThat(preview.has("execution_policy")).isFalse();
        var review = exchange("GET", API + "registrations/" + registration, null, headers("reviewer", "approver"));
        assertThat(review.status()).isEqualTo(200);
        assertThat(review.body().required("decision").asText()).isEqualTo("APPROVED");
        assertThat(review.body().required("comparison")).isEqualTo(preview.required("comparison"));
        assertThat(review.body().toString()).doesNotContain("legacy-private", "internal-note", "execution_policy");
        for (var body : List.of(progress, preview)) {
            assertThat(body.required("approval_status").asText()).isEqualTo("APPROVED");
            assertThat(body.required("can_start")).isEqualTo(BooleanNode.FALSE);
            assertThat(body.has("start_before")).isFalse();
            assertThat(body.required("start_conflict").asText()).isEqualTo(code);
            assertThat(body.toString()).doesNotContain("legacy-private", "internal-note", "reviewer",
                    "registration_id", "grant_id", "member_id", "case_id", "evidence_coverage");
        }
        for (String route : List.of(path, path + "/preview", path + "/events")) {
            var other = exchange("GET", route, null, headers("other", ROLE));
            assertThat(other.status()).isIn(403, 404);
            assertThat(other.body().toString()).doesNotContain(code, "APPROVED", "start_conflict");
        }
        var request = mapper.createObjectNode().put("registration_id", registration.toString())
                .put("registration_digest", digest);
        for (int i = 0; i < 2; i++) {
            var start = write(OWNER, ROLE, path + "/start", request, "start");
            assertThat(start.status()).isEqualTo(status);
            assertThat(start.body().required("code").asText()).isEqualTo(failure);
        }
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE resource_id=? AND actor_id=? AND decision='ALLOW'
                AND action IN ('study.progress','study.preview')
                """, study, OWNER)).isEqualTo(2);
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE resource_id=? AND action='study.start'
                AND decision='DENY' AND reason_code=?
                """, study, failure)).isEqualTo(2);
        assertThat(snapshot(path)).isEqualTo(progress);
        assertThat(snapshot(path + "/preview")).isEqualTo(preview);
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM job_admissions")).isZero();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isOne();
        assertThat(count("SELECT count(*) FROM registration_decisions WHERE decision='APPROVED'")).isOne();
        assertThat(count("""
                SELECT count(*) FROM experiment_registrations r JOIN eval_studies s USING(study_id)
                WHERE r.registration_id=? AND s.manifest=r.manifest AND r.registration_digest=?
                """, registration, digest)).isOne();
        verifyNoInteractions(stubPython);
    }

    @Test
    void dispatchUsesExactlyTheRegisteredAnalysisEvenWhenTheArmsAlreadyCarryIt() throws Exception {
        String digest = historicalApproval("boundAnalysis");
        String path = API + "studies/" + study;
        clearInvocations(stubPython);
        var progress = snapshot(path);
        var preview = snapshot(path + "/preview");
        for (var body : List.of(progress, preview)) {
            assertThat(body.required("approval_status").asText()).isEqualTo("APPROVED");
            assertThat(body.required("can_start")).isEqualTo(BooleanNode.TRUE);
            assertThat(body.has("start_conflict")).isFalse();
        }
        assertThat(progress.required("total")).isEqualTo(preview.required("queries"));
        verifyNoInteractions(stubPython);
        var request = mapper.createObjectNode().put("registration_id", registration.toString())
                .put("registration_digest", digest);
        for (int i = 0; i < 2; i++) {
            assertThat(write(OWNER, ROLE, path + "/start", request, "start").status()).isEqualTo(202);
        }
        assertThat(count("""
                SELECT count(*) FROM eval_jobs j JOIN experiment_registrations r USING(registration_id)
                WHERE r.registration_id=? AND r.registration_digest=?
                AND j.execution_policy->'analysis'=r.manifest->'analysis'
                AND r.manifest#>'{plans,0,policy,analysis}'=r.manifest->'analysis'
                """, registration, digest)).isEqualTo(3);
    }

    // The current API rejects these shapes. Simulate a previously approved, unexpired
    // publication in the disposable database, keeping all deferred constraints enabled.
    private String historicalApproval(String legacy) throws Exception {
        UUID suiteId = createSuite("papers", 1);
        var created = write(OWNER, ROLE, API + "studies", studyBody(List.of(suiteId)), "create");
        assertThat(created.status()).isEqualTo(201);
        UUID original = UUID.fromString(created.body().required("study_id").asText());
        var manifest = (ObjectNode) mapper.readTree(jdbc.queryForObject(
                "SELECT manifest::text FROM eval_studies WHERE study_id=?", String.class, original));
        manifest.put("study_id", study.toString());
        switch (legacy) {
            case "protocol" -> manifest.withObject("/analysis/protocol").put("treatment", "legacy-private");
            case "query" -> manifest.withObject("/plans/0/expected").remove("retrieval_candidate_k");
            case "families" -> manifest.withObject("/suites/0").remove("primary_family_count");
            case "cases" -> manifest.withObject("/plans/0/expected").remove("primary_scope");
            case "absentPolicy" -> manifest.withObject("/plans/0/policy").remove("warmup_queries");
            case "missingCaseIds" -> manifest.withObject("/plans/0/expected").remove("case_ids");
            case "noShare" -> manifest.withObject("/execution_policy").remove("share_index");
            case "swapped" -> manifest.withObject("/suites/0").put("primary_family_count", 0)
                    .put("refusal_only_family_count", 1);
            case "otherRules" -> {
                var rules = manifest.withObject("/analysis/inference/domains");
                rules.set("finance", rules.remove("papers"));
            }
            case "crossArm" -> manifest.withObject("/plans/0/expected/primary_scope").put("answerable_cases", 0);
            case "changedQuery" -> manifest.withObject("/plans/1/expected").put("retrieval_candidate_k", 21);
            case "privatePolicy" -> manifest.withObject("/execution_policy").put("failure_policy", "legacy-private");
            case "mixed" -> manifest.withObject("/suites/0").put("synthetic_source", false);
            case "policyDrift" -> manifest.withObject("/plans/1/policy").put("failure_policy", "unavailable");
            case "sharing" -> manifest.withObject("/plans/0/policy/index_snapshot").put("group_id", "legacy-private");
            case "missingArm" -> manifest.withArray("plans").remove(2);
            case "queryTotal" -> manifest.put("queries", 1);
            case "malformedTotal" -> manifest.put("queries", "legacy-private");
            case "hugeTotal" -> manifest.put("queries", 9_007_199_254_740_992L);
            case "negativeTotal" -> manifest.put("queries", -1);
            case "overTotal" -> manifest.put("queries", 120_001);
            case "tooManyFamilies" -> manifest.withObject("/suites/0").put("family_count", 12_001)
                    .put("primary_family_count", 12_001);
            case "duplicateReference" -> {
                String experiment = manifest.at("/plans/0/expected/experiment_id").asText();
                manifest.withObject("/plans/2/expected").put("experiment_id", experiment);
                manifest.withObject("/plans/2/policy/index_snapshot").putArray("experiment_ids").add(experiment);
            }
            case "boundAnalysis", "policyMismatch", "nullAnalysis", "missingSharedMetric" -> {
                manifest.required("plans").forEach(item -> ((ObjectNode) item.required("policy"))
                        .set("analysis", manifest.required("analysis").deepCopy()));
                if (legacy.equals("policyMismatch")) {
                    manifest.withObject("/plans/1/policy/analysis/inference").put("seed", 8019);
                } else if (legacy.equals("nullAnalysis")) {
                    manifest.withObject("/plans/1/policy").putNull("analysis");
                } else if (legacy.equals("missingSharedMetric")) {
                    manifest.withObject("/analysis").remove("primary_metric");
                }
            }
            case "missingPlanRef" -> manifest.withObject("/plans/0/expected").remove("plan_ref");
            case "binding" -> manifest.withObject("/plans/1/expected/suite_binding").put("arm_code", "legacy-private");
            case "batch" -> manifest.withObject("/plans/2/expected/suite_binding").put("batch_digest", EVIDENCE);
            case "classification" -> manifest.put("classification", "legacy-private");
            case "inference" -> {
                var rule = manifest.withObject("/analysis/inference/domains/papers");
                rule.set("evidence_coverage", rule.remove("minimum_evidence_observation_rate"));
                manifest.withObject("/suites/0").remove(List.of("primary_family_count", "refusal_only_family_count"));
                manifest.required("plans").forEach(item -> {
                    ((ObjectNode) item.required("expected")).remove("primary_scope");
                    ((ObjectNode) item.required("policy")).set("analysis", manifest.required("analysis"));
                });
            }
            default -> throw new AssertionError(legacy);
        }
        String digest = "sha256:" + HexFormat.of().formatHex(
                MessageDigest.getInstance("SHA-256").digest(CanonicalJson.bytes(manifest)));
        UUID grantId = UUID.randomUUID();
        transactions.executeWithoutResult(tx -> {
            jdbc.update("INSERT INTO eval_studies(study_id,owner_id,preview_digest,manifest) VALUES (?,?,?,?::jsonb)",
                    study, OWNER, digest, manifest.toString());
            jdbc.update("""
                    INSERT INTO study_arms(study_id,arm_code,config_digest)
                    SELECT ?,arm_code,config_digest FROM study_arms WHERE study_id=?
                    """, study, original);
            jdbc.update("""
                    INSERT INTO experiment_registrations(registration_id,study_id,registered_by,registration_digest,manifest)
                    SELECT ?,study_id,owner_id,preview_digest,manifest FROM eval_studies WHERE study_id=?
                    """, registration, study);
            jdbc.update("""
                    INSERT INTO registration_suites(registration_id,suite_id,pool_id,manifest_digest,batch_id)
                    SELECT ?,suite_id,pool_id,manifest_digest,batch_id FROM benchmark_suites
                    JOIN suite_plan_batches USING(suite_id) WHERE suite_id=?
                    """, registration, suiteId);
            jdbc.update("""
                    INSERT INTO registration_decisions(registration_id,decision,decided_by,reason,registration_digest)
                    VALUES (?,'APPROVED','reviewer','internal-note',?)
                    """, registration, digest);
            jdbc.update("""
                    INSERT INTO job_grants(grant_id,registration_id,suite_id,expires_at)
                    VALUES (?,?,?,clock_timestamp()+interval '1 day')
                    """, grantId, registration, suiteId);
            jdbc.update("""
                    INSERT INTO sealed_test_grants(grant_id,registration_id,suite_id,pool_id,batch_slot)
                    SELECT ?,?,suite_id,pool_id,1 FROM benchmark_suites WHERE suite_id=?
                    """, grantId, registration, suiteId);
            jdbc.update("""
                    INSERT INTO grant_arms(grant_id,arm_id,pool_id,config_digest,arm_slot)
                    SELECT ?,arm_id,pool_id,config_digest,1 FROM study_arms CROSS JOIN benchmark_suites
                    WHERE suite_id=? AND study_id=?
                    """, grantId, suiteId, study);
        });
        return digest;
    }

    @ParameterizedTest
    @ValueSource(booleans = {true, false})
    void pendingSnapshotDistinguishesAwaitingApprovalFromLostSubscription(boolean expire) throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 1)));
        String path = API + "studies/" + registration.remove("study_id").asText();
        var pending = snapshot(path);
        assertThat(pending.required("status").asText()).isEqualTo("PENDING");
        assertThat(pending.required("approval_status").asText()).isEqualTo("PENDING");
        assertThat(pending.required("can_start")).isEqualTo(BooleanNode.FALSE);
        assertThat(pending.required("subscription_allowed")).isEqualTo(BooleanNode.TRUE);
        try (var stream = open(path + "/events", headers(OWNER, ROLE))) {
            assertThat(stream.code()).isEqualTo(200);
            assertThat(next(stream).payload()).isEqualTo(pending);
            var permission = registration.deepCopy().put("reason", "approve before start")
                    .put("expires_at", Instant.now().plusSeconds(600).toString());
            var grant = write("reviewer", "approver", API + "grants", permission, "approve");
            assertThat(grant.status()).isEqualTo(200);
            var ready = next(stream);
            assertThat(ready.event()).isEqualTo("progress");
            assertThat(ready.payload()).isEqualTo(snapshot(path));
            assertThat(ready.id()).isGreaterThan(pending.required("cursor").asText());
            assertThat(ready.payload().required("subscription_allowed")).isEqualTo(BooleanNode.TRUE);
            assertThat(ready.payload().required("approval_status").asText()).isEqualTo("APPROVED");
            assertThat(ready.payload().required("can_start")).isEqualTo(BooleanNode.TRUE);
            assertThat(ready.payload().required("start_before").asText()).isNotBlank();
            UUID id = UUID.fromString(grant.body().at("/grant_ids/0").asText());
            if (expire) {
                assertThat(jdbc.update("UPDATE job_grants SET expires_at=now() WHERE grant_id=?", id)).isOne();
            } else {
                var revoke = write("reviewer", "approver", API + "grants/" + id + "/revoke",
                        mapper.createObjectNode().put("reason", "stop before start"), "stop");
                assertThat(revoke.status()).isEqualTo(200);
            }
            assertThat(next(stream)).isNull();
        }
        var stopped = snapshot(path);
        assertThat(stopped.required("status").asText()).isEqualTo("PENDING");
        assertThat(stopped.required("approval_status").asText()).isEqualTo(expire ? "EXPIRED" : "REVOKED");
        assertThat(stopped.required("can_start")).isEqualTo(BooleanNode.FALSE);
        assertThat(stopped.has("start_before")).isFalse();
        assertThat(stopped.required("subscription_allowed")).isEqualTo(BooleanNode.FALSE);
        assertThat(stopped.required("completed").intValue()).isZero();
        try (var refused = open(path + "/events?after=" + pending.required("cursor").asText(), headers(OWNER, ROLE))) {
            assertThat(refused.code()).isEqualTo(403);
        }
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
        assertThat(count("SELECT count(*) FROM sealed_test_grants")).isOne();
    }

    @Test
    void registrationAndRejectionAdvanceOnlyTheOwnersAggregateAndEndItsStream() throws Exception {
        var study = write(OWNER, ROLE, API + "studies", studyBody(List.of(createSuite("papers", 1))), "create");
        assertThat(study.status()).isEqualTo(201);
        String id = study.body().required("study_id").asText();
        String path = API + "studies/" + id;
        var initial = snapshot(path);
        assertThat(initial.required("approval_status").asText()).isEqualTo("UNREGISTERED");
        assertThat(initial.required("can_start")).isEqualTo(BooleanNode.FALSE);
        String cursor = initial.required("cursor").asText();
        String rejected;
        try (var stream = open(path + "/events?after=" + cursor, headers(OWNER, ROLE))) {
            assertThat(stream.code()).isEqualTo(200);
            var pins = mapper.createObjectNode().put("study_id", id)
                    .put("preview_digest", study.body().required("preview_digest").asText());
            var reg = write(OWNER, ROLE, API + "registrations", pins, "register");
            assertThat(reg.status()).isEqualTo(201);
            var pending = next(stream);
            assertThat(pending.id()).isGreaterThan(cursor);
            assertThat(pending.payload()).isEqualTo(snapshot(path));
            assertThat(pending.payload().required("approval_status").asText()).isEqualTo("PENDING");
            var reason = mapper.createObjectNode().put("reason", "internal-rejection")
                    .put("registration_digest", reg.body().required("registration_digest").asText());
            String details = API + "registrations/" + reg.body().required("registration_id").asText();
            assertThat(write("reviewer", "approver", details + "/reject", reason, "reject").status()).isEqualTo(200);
            var decision = next(stream);
            rejected = decision.id();
            assertThat(rejected).isGreaterThan(pending.id());
            assertThat(decision.event()).isEqualTo("terminal");
            assertThat(decision.payload()).isEqualTo(snapshot(path));
            assertThat(decision.payload().required("approval_status").asText()).isEqualTo("REJECTED");
            assertThat(decision.payload().required("can_start")).isEqualTo(BooleanNode.FALSE);
            assertThat(decision.payload().toString()).doesNotContain("reviewer", "internal-rejection", "registration");
            assertThat(next(stream)).isNull();
        }
        try (var ended = open(path + "/events?after=" + rejected, headers(OWNER, ROLE));
             var other = open(path + "/events?after=" + rejected, headers("other", ROLE))) {
            assertThat(ended.code()).isEqualTo(204);
            assertThat(other.code()).isEqualTo(403);
        }
        assertThat(count("SELECT count(*) FROM eval_jobs")).isZero();
    }

    @Test
    void cancellingASealedBatchEmitsOneAggregateTerminalFrame() throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("papers", 2)));
        String path = API + "studies/" + registration.remove("study_id").asText();
        var permission = registration.deepCopy().put("reason", "synthetic test")
                .put("expires_at", Instant.now().plusSeconds(600).toString());
        assertThat(write("reviewer", "approver", API + "grants", permission, "approve").status()).isEqualTo(200);
        assertThat(write(OWNER, ROLE, path + "/start", registration, "start").status()).isEqualTo(202);
        String before = snapshot(path).required("cursor").asText();
        try (var stream = open(path + "/events?after=" + before, headers(OWNER, ROLE))) {
            assertThat(stream.code()).isEqualTo(200);
            var command = mapper.createObjectNode().put("reason", "private-stop-marker");
            var stop = write(OWNER, ROLE, path + "/cancel", command, "stop");
            assertThat(stop.status()).isEqualTo(200);
            var terminal = next(stream);
            assertThat(terminal.event()).isEqualTo("terminal");
            assertThat(terminal.payload()).isEqualTo(stop.body()).isEqualTo(snapshot(path));
            assertThat(terminal.payload().required("status").asText()).isEqualTo("STOPPED");
            assertThat(terminal.payload().toString()).doesNotContain("private-stop-marker", "job_id", "case_id");
            assertThat(next(stream)).isNull();
            try (var ended = open(path + "/events?after=" + terminal.id(), headers(OWNER, ROLE))) {
                assertThat(ended.code()).isEqualTo(204);
            }
        }
    }

    @Test
    void sealedProgressIsAggregateOnlyAndStopsOnGrantRevocation(CapturedOutput output) throws Exception {
        var registration = registerStudy(OWNER, List.of(createSuite("confidential-papers", 2)));
        String path = API + "studies/" + registration.remove("study_id").asText();
        var permission = registration.deepCopy().put("reason", "private-approval-marker")
                .put("expires_at", Instant.now().plusSeconds(600).toString());
        var grant = write("reviewer", "approver", API + "grants", permission, "approve");
        assertThat(grant.status()).isEqualTo(200);
        assertThat(write(OWNER, ROLE, path + "/start", registration, "start").status()).isEqualTo(202);
        var summary = snapshot(path);
        var job = jdbc.queryForObject("SELECT job_id FROM eval_jobs LIMIT 1", UUID.class);
        try (var denied = open(path(job) + "/events", headers(OWNER, ROLE));
             var stream = open(path + "/events?after=" + summary.required("cursor").asText(), headers(OWNER, ROLE))) {
            assertThat(denied.code()).isEqualTo(403);
            assertThat(stream.code()).isEqualTo(200);
            assertThat(jobs.claim("worker", 1)).isPresent();
            var frame = next(stream);
            assertThat(frame.payload()).isEqualTo(snapshot(path));
            assertThat(frame.payload().size()).isEqualTo(10);
            assertThat(frame.payload().required("approval_status").asText()).isEqualTo("APPROVED");
            assertThat(frame.payload().required("can_start")).isEqualTo(BooleanNode.FALSE);
            assertThat(frame.payload().required("subscription_allowed")).isEqualTo(BooleanNode.TRUE);
            assertThat(frame.payload().required("visibility").asText()).isEqualTo("SEALED_PROGRESS_ONLY");
            assertThat(frame.payload().toString()).doesNotContain(job.toString(), "arm", "case", "reason",
                    "confidential-papers", "question", "answer", "score", "evidence", "attempt", "token");
            String id = grant.body().at("/grant_ids/0").asText();
            var revoke = write("reviewer", "approver", API + "grants/" + id + "/revoke",
                    mapper.createObjectNode().put("reason", "private-revocation-marker"), "stop");
            assertThat(revoke.status()).isEqualTo(200);
            jobs.sweep();
            assertThat(next(stream)).isNull();
        }
        assertThat(snapshot(path).required("subscription_allowed")).isEqualTo(BooleanNode.FALSE);
        try (var ended = open(path + "/events", headers(OWNER, ROLE))) {
            assertThat(ended.code()).isEqualTo(403);
        }
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='study.events' AND decision='DENY'"))
                .isGreaterThanOrEqualTo(2);
        assertThat(output.getAll()).doesNotContain("confidential-papers", "private-approval-marker",
                "private-revocation-marker", job.toString(), PROXY);
    }
}
