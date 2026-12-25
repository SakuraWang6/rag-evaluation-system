package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.awaitility.Awaitility.await;

import io.rageval.controlplane.jobs.DispatchReplica;
import java.net.URI;
import java.time.Duration;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import okhttp3.mockwebserver.MockResponse;
import okhttp3.mockwebserver.RecordedRequest;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.context.ApplicationContext;
import org.springframework.test.context.TestPropertySource;

@TestPropertySource(properties = "jobs.lease-seconds=1")
class ShortLeaseDispatchTest extends ManagedTestSupport {
    @Autowired ApplicationContext application;

    @Test
    void aSlowFailedHandoffCannotReclaimTheOnlySlotWhenAnotherReplicaSweeps() throws Exception {
        var stalled = submit(admit("one"));
        var ready = submit(admit("A"));
        String slowPath = "/internal/v1/executions/" + stalled;
        String readyPath = "/internal/v1/executions/" + ready;
        var slowAt = new CompletableFuture<Long>();
        var readyAt = new CompletableFuture<Long>();
        respondToRequest((index, request) -> {
            if (slowPath.equals(request.getPath()) && "PUT".equals(request.getMethod())) {
                slowAt.complete(System.nanoTime());
                return new MockResponse().setHeadersDelay(2, TimeUnit.SECONDS).setResponseCode(503);
            }
            if (readyPath.equals(request.getPath()) && "PUT".equals(request.getMethod())) {
                readyAt.complete(System.nanoTime());
                return new MockResponse().setBody("{\"run_id\":\"" + runId(ready) + "\"}");
            }
            return new MockResponse().setResponseCode("GET".equals(request.getMethod()) ? 503 : 204);
        });

        URI engine = URI.create("http://127.0.0.1:" + server.getPort());
        try (var first = new DispatchReplica(application, engine); var restarted = new DispatchReplica(application, engine)) {
            long start = System.nanoTime();
            first.tick();
            long stalledMs = Duration.ofNanos(slowAt.get(3, TimeUnit.SECONDS) - start).toMillis();
            await().atMost(Duration.ofSeconds(5)).pollInterval(Duration.ofMillis(50)).until(() -> {
                restarted.tick();
                return requests.stream().filter(r -> "PUT".equals(r.getMethod())).count() >= 2;
            });
            var dispatches = requests.stream().filter(r -> "PUT".equals(r.getMethod())).toList();
            assertThat(dispatches).extracting(RecordedRequest::getPath).containsExactly(slowPath, readyPath);
            for (var request : dispatches) {
                assertThat(mapper.readTree(request.getBody().clone().readUtf8()).required("lease_epoch").asLong()).isOne();
            }
            long readyMs = Duration.ofNanos(readyAt.get(3, TimeUnit.SECONDS) - start).toMillis();
            await().until(() -> requests.stream().anyMatch(r -> "GET".equals(r.getMethod())));
            assertThat(requests.stream().filter(r -> "GET".equals(r.getMethod())).map(RecordedRequest::getPath))
                    .containsExactly(slowPath);
            var status = exchange("GET", JOBS + "/" + stalled, null, operator());
            assertThat(status.body().required("reason_code").asText()).isEqualTo("LEASE_EXPIRED");
            System.out.printf("Short lease A(epoch=1)=%dms B(epoch=1)=%dms%n", stalledMs, readyMs);
        }
    }
}
