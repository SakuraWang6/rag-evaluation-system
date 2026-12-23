package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;

import java.sql.DriverManager;
import org.flywaydb.core.Flyway;
import org.junit.jupiter.api.Test;
import org.testcontainers.containers.PostgreSQLContainer;

class JobMigrationTest {
    @Test
    void existingUsageSurvivesProtocolUpgradeAndBackupRestoreWithoutInventingRoutesOrRepetitions() throws Exception {
        try (var db = new PostgreSQLContainer<>("postgres:18-alpine")) {
            db.start();
            var config = Flyway.configure().dataSource(db.getJdbcUrl(), db.getUsername(), db.getPassword());
            config.target("1").load().migrate();
            try (var connection = DriverManager.getConnection(db.getJdbcUrl(), db.getUsername(), db.getPassword());
                 var statement = connection.createStatement()) {
                statement.executeUpdate("""
                        INSERT INTO llm_usage_ledger
                            (registration_id, job_id, run_id, phase, trace_id, call_id, attempt_no, outcome)
                        VALUES (gen_random_uuid(), gen_random_uuid(), 'original', 'ingestion',
                                'before-upgrade', gen_random_uuid(), 1, 'UNMETERED_EXTERNAL')
                        """);
                assertThat(config.target("2").load().migrate().migrationsExecuted).isOne();
                statement.executeUpdate("""
                        INSERT INTO job_grants (grant_id, registration_id, suite_id, expires_at, revoked_at)
                        VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), now(), now())
                        """);
                assertThat(config.target("4").load().migrate().migrationsExecuted).isEqualTo(2);
                statement.executeUpdate("""
                        INSERT INTO llm_usage_ledger
                            (registration_id,job_id,run_id,phase,trace_id,call_id,attempt_no,provider,model,
                             model_revision,outcome,finished_at,input_tokens,output_tokens,cache_hit)
                        VALUES (gen_random_uuid(),gen_random_uuid(),'v4','warmup','old-call',gen_random_uuid(),1,
                                'mock','test-chat','r1','SUCCESS',now(),7,2,false)
                        """);
                assertThat(config.target("5").load().migrate().migrationsExecuted).isOne();
                statement.executeUpdate("""
                        INSERT INTO eval_studies(study_id,owner_id,preview_digest,manifest)
                        VALUES(gen_random_uuid(),'before-protocols','sha256:'||repeat('a',64),
                               '{"arms":{"A":"baseline","B":"candidate"}}'::jsonb)
                        """);
                assertThat(config.target("6").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("7").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("8").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("latest").load().migrate().migrationsExecuted).isZero();
                statement.execute("CREATE DATABASE restored");
            }

            var dump = db.execInContainer("pg_dump", "-U", db.getUsername(), "-Fc", "-f",
                    "/tmp/jobs.dump", db.getDatabaseName());
            assertThat(dump.getExitCode()).as(dump.getStderr()).isZero();
            var restore = db.execInContainer("pg_restore", "-U", db.getUsername(), "--exit-on-error",
                    "-d", "restored", "/tmp/jobs.dump");
            assertThat(restore.getExitCode()).as(restore.getStderr()).isZero();
            var restored = db.execInContainer("psql", "-U", db.getUsername(), "-d", "restored", "-Atc", """
                    SELECT run_id, (SELECT count(*) FROM job_grants WHERE revoked_at IS NOT NULL),
                        (SELECT count(*) FROM eval_jobs), (SELECT count(*) FROM flyway_schema_history WHERE success)
                    FROM llm_usage_ledger WHERE trace_id = 'before-upgrade';
                    SELECT run_id,input_tokens,output_tokens,route IS NULL,repetition IS NULL,warmup_index IS NULL
                    FROM llm_usage_ledger WHERE trace_id='old-call';
                    SELECT (SELECT count(*) FROM execution_revocations), (SELECT count(*) FROM study_cancellations);
                    SELECT manifest='{"arms":{"A":"baseline","B":"candidate"}}'::jsonb
                    FROM eval_studies WHERE owner_id='before-protocols';
                    """);
            assertThat(restored.getExitCode()).as(restored.getStderr()).isZero();
            assertThat(restored.getStdout().trim()).isEqualTo("original|1|0|8\nv4|7|2|t|t|t\n0|0\nt");
        }
    }
}
