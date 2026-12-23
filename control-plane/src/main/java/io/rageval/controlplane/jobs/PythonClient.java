package io.rageval.controlplane.jobs;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.CorrelationFilter;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.net.Proxy;
import java.net.URI;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.function.BiConsumer;
import java.util.regex.Pattern;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

/** Never forward a service bearer on redirect or include remote bodies in errors. */
@Component
public class PythonClient {
    private static final int MAX_RESPONSE = 4 * 1024 * 1024;
    private static final byte[] EMPTY = new byte[0];
    private final ObjectMapper mapper;
    private final ServiceTokens tokens;
    private final String base;
    private final OkHttpClient client = new OkHttpClient.Builder()
            .proxy(Proxy.NO_PROXY).followRedirects(false).followSslRedirects(false)
            .retryOnConnectionFailure(false).connectTimeout(Duration.ofSeconds(3))
            .callTimeout(Duration.ofSeconds(20)).build();

    // Whole-batch verification and the predeclared bootstrap run before the
    // first response byte. Keep the short handoff deadlines for single jobs.
    private final OkHttpClient batchClient = client.newBuilder()
            .callTimeout(Duration.ofHours(2)).readTimeout(Duration.ofHours(2))
            .writeTimeout(Duration.ofMinutes(2)).build();

    PythonClient(@Value("${jobs.python-url:http://127.0.0.1:8765}") URI endpoint,
                 ObjectMapper mapper, ServiceTokens tokens) {
        if (endpoint.getHost() == null || endpoint.getUserInfo() != null || endpoint.getQuery() != null
                || endpoint.getFragment() != null || !("https".equals(endpoint.getScheme())
                || "http".equals(endpoint.getScheme())
                && Set.of("localhost", "127.0.0.1", "[::1]").contains(endpoint.getHost()))) {
            throw new IllegalArgumentException("Use HTTPS or loopback HTTP for the managed engine");
        }
        this.base = endpoint.toString().replaceFirst("/+$", "") + "/internal/v1";
        this.tokens = tokens;
        this.mapper = mapper;
    }

    /** Pre-registration hook. Persist the original Python plan digest with this metadata. */
    public ObjectNode resolve(String experimentId) throws IOException {
        byte[] body = mapper.writeValueAsBytes(Map.of("experiment_id", experimentId));
        var result = exchange("POST", "/plans/resolve", "resolve", null, ServiceTokens.digest(body), 0, body);
        if (!experimentId.equals(result.path("experiment_id").textValue())) {
            throw new GatewayException(409, "PLAN_DRIFT");
        }
        return result;
    }

    // Every chunk rechecks the whole study's eligibility. A conflict affecting
    // an earlier chunk must still stop a later one before a slot is spent.
    // Consume one bounded response at a time when verifying a large study.
    static final int MAX_BATCH_PLANS = 2048;
    private static final Pattern MANIFEST_DIGEST = Pattern.compile("[0-9a-f]{64}");

    void resolveEach(List<String> ids, List<String> suiteDigests,
                     BiConsumer<Integer, ObjectNode> consumer) throws IOException {
        if (ids.isEmpty() || new HashSet<>(ids).size() != ids.size()) {
            throw new GatewayException(422, "INVALID_PLAN_REFERENCE");
        }
        for (int from = 0; from < ids.size(); from += MAX_BATCH_PLANS) {
            var batch = resolveBatch(ids.subList(from, Math.min(from + MAX_BATCH_PLANS, ids.size())), suiteDigests);
            for (int i = 0; i < batch.size(); i++) {
                consumer.accept(from + i, batch.get(i));
            }
        }
    }

    public List<ObjectNode> resolveBatch(List<String> ids, List<String> suiteDigests) throws IOException {
        if (suiteDigests.isEmpty() || suiteDigests.size() > ReportCapacity.MAX_DOCUMENTS
                || new HashSet<>(suiteDigests).size() != suiteDigests.size()
                || suiteDigests.stream().anyMatch(pin -> pin == null || !MANIFEST_DIGEST.matcher(pin).matches())) {
            throw new GatewayException(422, "INVALID_SUITE");
        }
        if (ids.isEmpty() || ids.size() > MAX_BATCH_PLANS || new HashSet<>(ids).size() != ids.size()
                || ids.stream().anyMatch(id -> !ReportCapacity.validId(id))) {
            throw new GatewayException(422, "INVALID_PLAN_REFERENCE");
        }
        byte[] body = mapper.writeValueAsBytes(Map.of("experiment_ids", ids, "manifest_digests", suiteDigests));
        var plans = exchange("POST", "/plans/resolve-batch", "resolve-batch", null,
                ServiceTokens.digest(body), 0, body).path("plans");
        if (!plans.isArray() || plans.size() != ids.size()) {
            throw new GatewayException(409, "PLAN_DRIFT");
        }
        var verified = new ArrayList<ObjectNode>(ids.size());
        for (var item : plans) {
            if (!(item instanceof ObjectNode plan)
                    || !ids.get(verified.size()).equals(plan.path("experiment_id").textValue())) {
                throw new GatewayException(409, "PLAN_DRIFT");
            }
            verified.add(plan);
        }
        return verified;
    }

    public ObjectNode resolveSuite(String key, int revision, String digest) throws IOException {
        String pin = digest.replaceFirst("^sha256:", "");
        byte[] body = mapper.writeValueAsBytes(Map.of(
                "suite_key", key, "revision", revision, "manifest_digest", pin));
        var result = exchange("POST", "/suites/resolve", "resolve-suite", null, ServiceTokens.digest(body), 0, body);
        if (!key.equals(result.path("suite_key").textValue()) || !result.path("revision").isInt()
                || revision != result.path("revision").intValue()
                || !pin.equals(result.path("manifest_digest").textValue())) {
            throw new GatewayException(409, "SUITE_DRIFT");
        }
        return result;
    }

    ObjectNode report(boolean freeze, byte[] body) {
        if (freeze && body.length > ReportCapacity.MAX_FREEZE_BYTES) {
            throw new GatewayException(422, "REPORT_CAPACITY_EXCEEDED");
        }
        try {
            return exchange("POST", freeze ? "/reports/freeze" : "/reports/read",
                    freeze ? "freeze-report" : "read-report", null, ServiceTokens.digest(body), 0, body);
        } catch (java.io.InterruptedIOException timeout) {
            throw new GatewayException(504, "REPORT_TIMEOUT");
        } catch (IOException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
    }

    String accept(Lease lease) throws IOException {
        String path = "/executions/" + lease.jobId();
        ObjectNode result;
        try {
            result = exchange("PUT", path, "dispatch", lease, mapper.writeValueAsBytes(lease.payload()));
        } catch (IOException lost) {
            // PUT may have committed. Look up its durable mapping under the same epoch.
            result = exchange("GET", path, "status", lease, EMPTY);
            if (result.path("lease_epoch").asLong() != lease.leaseEpoch()) {
                throw lost;
            }
        }
        String runId = result.path("run_id").textValue();
        if (runId == null || runId.isBlank()) {
            throw new GatewayException(409, "INVALID_RUN_BINDING");
        }
        return runId;
    }

    ObjectNode review(Job job, ObjectNode request) {
        try {
            return exchange("POST", "/executions/" + job.id() + "/review", "review", job.id(),
                    job.planDigest(), job.epoch(), mapper.writeValueAsBytes(request));
        } catch (IOException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
    }

    void stop(Lease lease, String decision) throws IOException {
        byte[] body = decision == null ? EMPTY : mapper.writeValueAsBytes(Map.of(decision, true));
        exchange("POST", "/executions/" + lease.jobId() + "/stop", "stop", lease, body);
    }

    private ObjectNode exchange(String method, String path, String purpose, Lease lease, byte[] body) throws IOException {
        return exchange(method, path, purpose, lease.jobId(), lease.planDigest(), lease.leaseEpoch(), body, lease.traceId());
    }

    private ObjectNode exchange(String method, String path, String purpose, UUID id,
                                String plan, long epoch, byte[] body) throws IOException {
        return exchange(method, path, purpose, id, plan, epoch, body, CorrelationFilter.currentTrace());
    }

    private ObjectNode exchange(String method, String path, String purpose, UUID id,
                                String plan, long epoch, byte[] body, String trace) throws IOException {
        String bearer = tokens.issue(purpose, id, plan, epoch, body);
        Request request = new Request.Builder().url(base + path)
                // Handoffs are infrequent and often immediately follow a process restart.
                .header("Connection", "close")
                .header("X-Trace-Id", trace)
                .header("Authorization", "Bearer " + bearer)
                .method(method, method.equals("GET") ? null : RequestBody.create(body, MediaType.get("application/json")))
                .build();
        boolean bulkRead = purpose.equals("read-report") || purpose.equals("resolve-suite")
                || purpose.equals("resolve-batch");
        int limit = bulkRead ? ReportCapacity.MAX_SUMMARY_BYTES : MAX_RESPONSE;
        var transport = bulkRead || purpose.equals("freeze-report") ? batchClient : client;
        try (var response = transport.newCall(request).execute()) {
            if (!response.isSuccessful()) {
                if (purpose.equals("read-report") && (response.code()==403 || response.code()==401)) {
                    throw new GatewayException(403, "DISCLOSURE_FORBIDDEN");
                }
                if (response.code() == 413 && (bulkRead || purpose.equals("freeze-report"))) {
                    throw new GatewayException(422, "REPORT_CAPACITY_EXCEEDED");
                }
                if (response.code() >= 500 || response.code() == 423 || response.code() == 429
                        || purpose.equals("status") && response.code() == 404) {
                    throw new IOException("Engine unavailable or handoff not yet confirmed");
                }
                throw new GatewayException(409, purpose.endsWith("-report") ? "ARTIFACT_INVALID" : "ENGINE_REJECTED");
            }
            if (purpose.equals("stop")) {
                return mapper.createObjectNode();
            }
            if (response.body().contentLength() > limit) {
                throw new GatewayException(502, "ENGINE_RESPONSE_TOO_LARGE");
            }
            byte[] bytes = response.body().byteStream().readNBytes(limit + 1);
            if (bytes.length > limit) {
                throw new GatewayException(502, "ENGINE_RESPONSE_TOO_LARGE");
            }
            if (!(mapper.readTree(bytes) instanceof ObjectNode result)) {
                throw new IOException("Malformed engine reply");
            }
            return result;
        }
    }
}
