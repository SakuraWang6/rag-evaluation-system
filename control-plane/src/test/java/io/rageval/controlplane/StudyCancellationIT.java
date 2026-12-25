package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.concurrent.CyclicBarrier;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.test.context.TestPropertySource;

/** Opt-in HTTP timings with dispatch disabled. Count aggregate statements independently of machine speed. */
@TestPropertySource(properties = "test.count-statements=true")
class StudyCancellationIT extends GovernanceSupport {

    @Override
    void setupEngine() throws Exception {
        ENGINE.stop();
    }

    @Override
    Duration requestTimeout() {
        return Duration.ofSeconds(135);
    }

    static IntStream sizes() {
        return IntStream.range(0, 3).flatMap(round -> IntStream.of(24, 120, 480, 1200));
    }

    private int aggregateCalls() {
        return count("""
                SELECT coalesce(sum(calls),0) FROM pg_stat_statements
                WHERE query NOT ILIKE '%pg_stat_statements%'
                  AND (query ILIKE '%study_progress%' OR query ILIKE '%sum(completed)%')
                """);
    }

    private record Batch(String path, String grant, long startMs) {}

    private Batch launch(String key, int documents) throws Exception {
        var registration = registerStudy("owner", List.of(createSuite(key, documents)));
        String path = "/api/v1/studies/" + registration.remove("study_id").asText();
        var approval = registration.deepCopy().put("reason", "synthetic capacity test")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        var reply = write("reviewer", "approver", "/api/v1/grants", approval, "approve-" + key);
        assertThat(reply.status()).isEqualTo(200);
        long before = System.nanoTime();
        var started = write("owner", "researcher", path + "/start", registration, "start-" + key);
        long startMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - before);
        assertThat(started.status()).isEqualTo(202);
        return new Batch(path, reply.body().at("/grant_ids/0").asText(), startMs);
    }

    private void revoke(Batch batch) throws Exception {
        var reason = mapper.createObjectNode().put("reason", "withdraw after launch");
        var revoked = write("reviewer", "approver", "/api/v1/grants/" + batch.grant() + "/revoke",
                reason, "withdraw-" + batch.grant());
        assertThat(revoked.status()).isEqualTo(200);
    }

    @Test
    void concurrentSweepsKeepEachStudyCursorContiguous() throws Exception {
        revoke(launch("papers", 90));
        revoke(launch("finance", 90));
        int workers = 6;
        var barrier = new CyclicBarrier(workers);
        try (var threads = Executors.newVirtualThreadPerTaskExecutor()) {
            var results = IntStream.range(0, workers).mapToObj(i -> threads.submit(() -> {
                barrier.await(10, TimeUnit.SECONDS);
                return jobs.sweep();
            })).toList();
            for (var result : results) {
                assertThat(result.get(30, TimeUnit.SECONDS)).isEmpty();
            }
        }
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='NEEDS_REVIEW' AND reason_code='GRANT_REVOKED'"))
                .isEqualTo(540);
        assertThat(count("SELECT count(DISTINCT (study_id,seq)) FROM run_events WHERE seq BETWEEN 1 AND 540"))
                .isEqualTo(1080);
        assertThat(count("""
                SELECT count(*) FROM study_event_cursors WHERE event_seq=540 AND progress_seq=2
                    AND last_completed=0 AND last_status='NEEDS_REVIEW'
                """)).isEqualTo(2);
    }

    @ParameterizedTest
    @ValueSource(ints = {24, 120, 480})
    void revokedQueuedBatchAggregatesOncePerSweep(int documents) throws Exception {
        int queued = documents * 3;
        revoke(launch("papers", documents));
        int remaining = count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED'");
        assertThat(remaining).isEqualTo(queued);
        jdbc.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements");
        jdbc.execute("SELECT pg_stat_statements_reset()");
        int rounds = 0;
        long before = System.nanoTime();
        while (remaining > 0) {
            assertThat(jobs.sweep()).isEmpty();
            int next = count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED'");
            assertThat(next).isLessThan(remaining);
            rounds++;
            remaining = next;
        }
        long sweepMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - before);
        int aggregates = aggregateCalls();
        System.out.printf("Revocation jobs=%d rounds=%d sweepMs=%d aggregates=%d%n", queued, rounds, sweepMs, aggregates);
        assertThat(rounds).isEqualTo(Math.ceilDiv(queued, 100));
        assertThat(aggregates).isEqualTo(rounds);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='NEEDS_REVIEW' AND reason_code='GRANT_REVOKED'"))
                .isEqualTo(queued);
        assertThat(count("SELECT count(*) FROM job_audit WHERE action='NEEDS_REVIEW' AND reason_code='GRANT_REVOKED'"))
                .isEqualTo(queued);
        assertThat(count("""
                SELECT count(*) FROM run_events WHERE event_type='NEEDS_REVIEW' AND visibility='SEALED_PROGRESS_ONLY'
                    AND job_status='NEEDS_REVIEW' AND completed=0 AND job_completed=0 AND job_total=10 AND total=?
                """, queued * 10)).isEqualTo(queued);
        assertThat(count("SELECT count(DISTINCT seq) FROM run_events WHERE seq BETWEEN 1 AND ?", queued * 2))
                .isEqualTo(queued * 2);
        // The visible aggregate changes once. Its cursor must not leak how many sweeps finished.
        assertThat(count("""
                SELECT count(*) FROM study_event_cursors WHERE event_seq=? AND progress_seq=2
                    AND last_completed=0 AND last_status='NEEDS_REVIEW'
                """, queued * 2)).isOne();
        assertThat(jobs.sweep()).isEmpty();
        assertThat(aggregateCalls()).isEqualTo(aggregates);
    }

    @ParameterizedTest
    @MethodSource("sizes")
    void cancellationUsesOneBatchAggregateAndOneOwnerSnapshot(int documents) throws Exception {
        int jobs = documents * 3;
        var batch = launch("papers", documents);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED'")).isEqualTo(jobs);
        var reason = mapper.createObjectNode().put("reason", "stop rehearsal");
        jdbc.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements");
        jdbc.execute("SELECT pg_stat_statements_reset()");
        long before = System.nanoTime();
        var stop = write("owner", "researcher", batch.path() + "/cancel", reason, "stop");
        long stopMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - before);
        assertThat(stop.status()).as(stop.body().toString()).isEqualTo(200);
        assertThat(stop.body().required("status").asText()).isEqualTo("STOPPED");
        assertThat(stop.body().required("total").intValue()).isEqualTo(jobs * 10);

        int aggregates = aggregateCalls();
        System.out.printf("Study cancellation jobs=%d startMs=%d cancelMs=%d aggregates=%d%n",
                jobs, batch.startMs(), stopMs, aggregates);
        assertThat(aggregates).isEqualTo(2);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='CANCELLED'")).isEqualTo(jobs);
        assertThat(count("SELECT count(*) FROM job_audit WHERE action='CANCELLED' AND reason_code='STUDY_CANCELLED'"))
                .isEqualTo(jobs);
        assertThat(count("""
                SELECT count(*) FROM run_events WHERE event_type='CANCELLED' AND visibility='SEALED_PROGRESS_ONLY'
                    AND job_status='CANCELLED' AND completed=0 AND job_completed=0 AND job_total=10 AND total=?
                """, jobs * 10)).isEqualTo(jobs);
        assertThat(count("SELECT count(DISTINCT seq) FROM run_events WHERE seq BETWEEN 1 AND ?", jobs * 2))
                .isEqualTo(jobs * 2);
        assertThat(count("""
                SELECT count(*) FROM study_event_cursors WHERE event_seq=? AND progress_seq=2
                    AND last_completed=0 AND last_status='STOPPED'
                """, jobs * 2)).isOne();
    }
}
