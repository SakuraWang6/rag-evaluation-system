package io.rageval.controlplane.jobs;

import static java.nio.charset.StandardCharsets.US_ASCII;

import io.micrometer.core.instrument.Counter;
import io.micrometer.core.instrument.MeterRegistry;
import jakarta.annotation.PostConstruct;
import jakarta.annotation.PreDestroy;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.data.redis.listener.ChannelTopic;
import org.springframework.data.redis.listener.RedisMessageListenerContainer;
import org.springframework.stereotype.Component;
import org.springframework.transaction.event.TransactionalEventListener;

/** Pub/Sub is an expendable wake-up, never a source of data or authorization. */
@Component
@ConditionalOnProperty(name = "jobs.governance-enabled", havingValue = "true")
class ProgressSignals {
    private static final String CHANNEL = "rag-eval:progress:v1";
    private final Set<Watch> watches = ConcurrentHashMap.newKeySet();
    private final ArrayBlockingQueue<UUID> pending = new ArrayBlockingQueue<>(256);
    private final RedisMessageListenerContainer subscriber = new RedisMessageListenerContainer();
    private final StringRedisTemplate redis;
    private final boolean enabled;
    private final Counter missed;
    private final Counter wakeups;
    private Thread publisher;
    private Thread listener;

    ProgressSignals(StringRedisTemplate redis, MeterRegistry metrics,
                    @Value("${jobs.progress-redis-enabled:true}") boolean enabled) {
        this.redis = redis;
        this.enabled = enabled;
        this.missed = metrics.counter("rag.progress.missed.notifications");
        this.wakeups = metrics.counter("rag.progress.wakeups");
    }

    @PostConstruct
    void start() {
        if (!enabled) {
            return;
        }
        subscriber.setConnectionFactory(redis.getRequiredConnectionFactory());
        subscriber.setTaskExecutor(Thread::startVirtualThread);
        subscriber.addMessageListener((message, pattern) -> {
            if (message.getBody().length == 36) {
                String id = new String(message.getBody(), US_ASCII);
                watches.forEach(watch -> {
                    if (watch.id.equals(id)) {
                        wakeups.increment();
                        watch.signal();
                    }
                });
            }
        }, new ChannelTopic(CHANNEL));
        subscriber.afterPropertiesSet();
        // A Redis outage at boot must not disable the durable replay path.
        listener = Thread.startVirtualThread(() -> {
            while (!Thread.currentThread().isInterrupted()) {
                try {
                    subscriber.start();
                    return;
                } catch (RuntimeException unavailable) {
                    missed.increment();
                    try {
                        Thread.sleep(5000);
                    } catch (InterruptedException stopped) {
                        return;
                    }
                }
            }
        });
        publisher = Thread.startVirtualThread(() -> {
            while (!Thread.currentThread().isInterrupted()) {
                try {
                    redis.convertAndSend(CHANNEL, pending.take().toString());
                } catch (InterruptedException stopped) {
                    return;
                } catch (RuntimeException unavailable) {
                    missed.increment();
                }
            }
        });
    }

    @TransactionalEventListener
    public void committed(JobStore.ProgressChanged change) {
        if (enabled && !pending.offer(change.job())) {
            missed.increment();
        }
    }

    Watch subscribe(UUID job) {
        var watch = new Watch(job);
        if (job != null) {
            watches.add(watch);
        }
        return watch;
    }

    final class Watch implements AutoCloseable {
        private final String id;
        private final ArrayBlockingQueue<Boolean> ready = new ArrayBlockingQueue<>(1);

        Watch(UUID job) {
            this.id = job == null ? "" : job.toString();
        }

        void signal() {
            ready.offer(true);
        }

        void await(long millis) throws InterruptedException {
            ready.poll(millis, TimeUnit.MILLISECONDS);
        }

        @Override
        public void close() {
            watches.remove(this);
            signal();
        }
    }

    @PreDestroy
    void shutdown() throws Exception {
        if (enabled) {
            listener.interrupt();
            publisher.interrupt();
            subscriber.destroy();
        }
    }
}
