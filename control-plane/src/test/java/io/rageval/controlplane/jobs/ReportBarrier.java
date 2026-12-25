package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.doAnswer;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import org.springframework.transaction.support.TransactionSynchronizationManager;

/** Pause a real engine response after computation or redemption, before the controller receives it. */
public final class ReportBarrier implements AutoCloseable {
    private final CountDownLatch waiting = new CountDownLatch(1);
    private final CountDownLatch release = new CountDownLatch(1);
    private final AtomicInteger calls = new AtomicInteger();
    private volatile boolean databaseBound;

    public ReportBarrier(PythonClient client, boolean freeze) {
        doAnswer(invocation -> {
            calls.incrementAndGet();
            databaseBound = TransactionSynchronizationManager.isActualTransactionActive()
                    || !TransactionSynchronizationManager.getResourceMap().isEmpty();
            var reply = invocation.callRealMethod();
            waiting.countDown();
            assertThat(release.await(8, TimeUnit.SECONDS)).isTrue();
            return reply;
        }).when(client).report(eq(freeze), any(byte[].class));
    }

    public void awaitResponse() throws InterruptedException {
        assertThat(waiting.await(7, TimeUnit.SECONDS)).as("real engine response").isTrue();
    }

    public void check() {
        assertThat(calls.get()).isOne();
        assertThat(databaseBound).as("database resources held during the engine call").isFalse();
    }

    public void resume() {
        release.countDown();
    }

    @Override
    public void close() {
        resume();
    }
}
