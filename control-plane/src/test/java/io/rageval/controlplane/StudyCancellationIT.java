package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.concurrent.TimeUnit;
import java.util.stream.IntStream;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;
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

    @ParameterizedTest
    @MethodSource("sizes")
    void cancellationUsesOneBatchAggregateAndOneOwnerSnapshot(int documents) throws Exception {
        int jobs = documents * 3;
        var registration = registerStudy("owner", List.of(createSuite("papers", documents)));
        String path = "/api/v1/studies/" + registration.remove("study_id").asText();
        var approval = registration.deepCopy().put("reason", "synthetic capacity test")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        assertThat(write("reviewer", "approver", "/api/v1/grants", approval, "approve").status()).isEqualTo(200);

        long before = System.nanoTime();
        var start = write("owner", "researcher", path + "/start", registration, "start");
        long startMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - before);
        assertThat(start.status()).isEqualTo(202);
        assertThat(count("SELECT count(*) FROM eval_jobs WHERE status='QUEUED'")).isEqualTo(jobs);
        var reason = mapper.createObjectNode().put("reason", "stop rehearsal");
        jdbc.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements");
        jdbc.execute("SELECT pg_stat_statements_reset()");
        before = System.nanoTime();
        var stop = write("owner", "researcher", path + "/cancel", reason, "stop");
        long stopMs = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - before);
        assertThat(stop.status()).as(stop.body().toString()).isEqualTo(200);
        assertThat(stop.body().required("status").asText()).isEqualTo("STOPPED");
        assertThat(stop.body().required("total").intValue()).isEqualTo(jobs * 10);

        int aggregates = count("""
                SELECT coalesce(sum(calls),0) FROM pg_stat_statements
                WHERE query NOT ILIKE '%pg_stat_statements%'
                  AND (query ILIKE '%study_progress%' OR query ILIKE '%sum(completed)%')
                """);
        System.out.printf("Study cancellation jobs=%d startMs=%d cancelMs=%d aggregates=%d%n",
                jobs, startMs, stopMs, aggregates);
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
