package io.rageval.controlplane.transport;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import io.rageval.controlplane.api.ModelCall;
import io.rageval.controlplane.config.GatewayProperties;
import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.ConnectException;
import java.net.Proxy;
import java.time.Duration;
import java.time.Instant;
import java.time.ZonedDateTime;
import java.time.format.DateTimeFormatter;
import java.time.format.DateTimeParseException;
import java.util.List;
import java.util.concurrent.TimeUnit;
import javax.net.SocketFactory;
import okhttp3.Call;
import okhttp3.EventListener;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okio.BufferedSink;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.stereotype.Component;

/** A single physical send. Only the gateway retry loop may create another call. */
@Component
public class UpstreamClient {
    private static final int MAX_RESPONSE_BYTES = 16 * 1024 * 1024;
    private final GatewayProperties settings;
    private final ObjectMapper mapper;
    private final OkHttpClient client;

    public UpstreamClient(GatewayProperties settings, ObjectMapper mapper, ObjectProvider<SocketFactory> sockets) {
        this.settings = settings;
        this.mapper = mapper;
        this.client = new OkHttpClient.Builder()
                .socketFactory(sockets.getIfAvailable(SocketFactory::getDefault))
                .proxy(Proxy.NO_PROXY)
                .connectTimeout(settings.connectTimeout())
                .readTimeout(settings.readTimeout())
                .writeTimeout(settings.readTimeout())
                .followRedirects(false)
                .followSslRedirects(false)
                .retryOnConnectionFailure(false)
                .build();
    }

    public UpstreamResponse send(ModelCall call, Duration remaining) throws IOException, InterruptedException {
        var provider = settings.providers().get(call.binding().provider());
        String url = provider.baseUrl().toString().replaceFirst("/+$", "") + call.route().substring("/v1".length());
        var request = new Request.Builder()
                .url(url)
                .header("Authorization", "Bearer " + provider.apiKey())
                .header("X-Trace-Id", call.traceId())
                .header("X-Call-Id", call.callId().toString())
                .post(new SingleUseBody(mapper.writeValueAsBytes(call.body())))
                .build();
        var progress = new DispatchProgress();
        Call http = client.newBuilder().eventListener(progress).build().newCall(request);
        http.timeout().timeout(Math.max(1, remaining.toNanos()), TimeUnit.NANOSECONDS);
        try (var response = http.execute()) {
            if (!response.isSuccessful()) {
                var proof = response.headers("X-Upstream-Executed");
                boolean rejected = proof.size() == 1 && "false".equalsIgnoreCase(proof.getFirst());
                return new UpstreamResponse(response.code(), rejected, retryAfter(response.headers("Retry-After")), null);
            }
            byte[] bytes = response.body().byteStream().readNBytes(MAX_RESPONSE_BYTES + 1);
            if (bytes.length > MAX_RESPONSE_BYTES) {
                throw new IOException("Upstream response too large");
            }
            JsonNode body = mapper.readTree(bytes);
            if (body == null || containsKey(body, provider.apiKey())) {
                throw new IOException("Unsafe upstream response");
            }
            return new UpstreamResponse(response.code(), false, null, body);
        } catch (IOException ex) {
            if (Thread.interrupted()) {
                throw new InterruptedException();
            }
            if (!progress.headersStarted && (ex instanceof ConnectException || ex instanceof InterruptedIOException)) {
                throw new BeforeDispatchException(ex);
            }
            throw ex;
        }
    }

    private static boolean containsKey(JsonNode node, String key) {
        if (node.isTextual()) {
            return node.textValue().contains(key);
        }
        if (node.isObject()) {
            return node.properties().stream().anyMatch(entry ->
                    entry.getKey().contains(key) || containsKey(entry.getValue(), key));
        }
        for (JsonNode item : node) {
            if (containsKey(item, key)) {
                return true;
            }
        }
        return false;
    }

    static Duration retryAfter(List<String> values) {
        Duration wait = Duration.ZERO;
        for (String value : values) {
            Duration delay;
            if (value.matches("[0-9]+")) {
                // A very large delay must exhaust the deadline, never wrap around to zero.
                delay = Duration.ofSeconds(value.length() > 9 ? Integer.MAX_VALUE : Long.parseLong(value));
            } else {
                try {
                    Instant time = ZonedDateTime.parse(value, DateTimeFormatter.RFC_1123_DATE_TIME).toInstant();
                    delay = Duration.between(Instant.now(), time);
                } catch (DateTimeParseException ignored) {
                    continue;
                }
            }
            if (delay.compareTo(wait) > 0) {
                wait = delay;
            }
        }
        return wait;
    }

    private static final class DispatchProgress extends EventListener {
        private boolean headersStarted;

        @Override
        public void requestHeadersStart(Call call) {
            headersStarted = true;
        }
    }

    // OkHttp can otherwise follow up a 503 with Retry-After: 0 even with network retries off.
    private static final class SingleUseBody extends RequestBody {
        private final byte[] payload;

        private SingleUseBody(byte[] payload) {
            this.payload = payload;
        }

        @Override
        public MediaType contentType() {
            return MediaType.get("application/json");
        }

        @Override
        public long contentLength() {
            return payload.length;
        }

        @Override
        public boolean isOneShot() {
            return true;
        }

        @Override
        public void writeTo(BufferedSink sink) throws IOException {
            sink.write(payload);
        }
    }
}
