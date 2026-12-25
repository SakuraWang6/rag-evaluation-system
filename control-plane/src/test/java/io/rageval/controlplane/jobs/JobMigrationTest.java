package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.List;
import org.assertj.core.api.ThrowableAssert.ThrowingCallable;
import org.flywaydb.core.Flyway;
import org.junit.jupiter.api.Test;
import org.springframework.core.NestedExceptionUtils;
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
                insertV8Plan(statement);
                assertThat(config.target("9").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("10").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("11").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("12").load().migrate().migrationsExecuted).isOne();
                assertThat(config.target("latest").load().migrate().migrationsExecuted).isZero();
                statement.execute("CREATE DATABASE restored");
            }

            dumpAndRestore(db);
            var restored = db.execInContainer("psql", "-U", db.getUsername(), "-d", "restored", "-Atc", """
                    SELECT run_id, (SELECT count(*) FROM job_grants WHERE revoked_at IS NOT NULL),
                        (SELECT count(*) FROM eval_jobs), (SELECT count(*) FROM flyway_schema_history WHERE success)
                    FROM llm_usage_ledger WHERE trace_id = 'before-upgrade';
                    SELECT run_id,input_tokens,output_tokens,route IS NULL,repetition IS NULL,warmup_index IS NULL
                    FROM llm_usage_ledger WHERE trace_id='old-call';
                    SELECT (SELECT count(*) FROM execution_revocations), (SELECT count(*) FROM study_cancellations);
                    SELECT manifest='{"arms":{"A":"baseline","B":"candidate"}}'::jsonb
                    FROM eval_studies WHERE owner_id='before-protocols';
                    SELECT (SELECT count(*) FROM suite_plan_batches), (SELECT count(*) FROM suite_plans),
                           expected->>'seed' FROM suite_plans_archive_v8;
                    """);
            assertThat(restored.getExitCode()).as(restored.getStderr()).isZero();
            assertThat(restored.getStdout().trim()).isEqualTo("original|1|0|12\nv4|7|2|t|t|t\n0|0\nt\n0|0|17");
        }
    }

    @Test
    void catalogUpgradeRequiresDrainedJobsAndCannotReopenRetiredReviewsAfterRestore() throws Exception {
        try (var db = new PostgreSQLContainer<>("postgres:18-alpine")) {
            db.start();
            var config = Flyway.configure().dataSource(db.getJdbcUrl(), db.getUsername(), db.getPassword())
                    .initSql("SET statement_timeout = '5s'");
            config.target("8").load().migrate();
            var upgrade = config.target("9").load();
            String history;
            try (var connection = DriverManager.getConnection(db.getJdbcUrl(), db.getUsername(), db.getPassword());
                 var sql = connection.createStatement()) {
                insertV8Plan(sql);
                // Give each status its own attempt so no other active job can mask a missed guard.
                for (String status : List.of("QUEUED", "PREPARING", "RUNNING", "INTERRUPTED",
                        "RECOVERING", "PUBLISHING", "NEEDS_REVIEW")) {
                    insertV8Job(connection, status, status, false);
                    assertBlocked(upgrade, sql, "55000", "unfinished jobs block catalog upgrade");
                    assertThat(sql.executeUpdate("""
                            UPDATE eval_jobs SET status='CANCELLED', lease_owner=NULL, lease_until=NULL
                            WHERE status <> 'CANCELLED'
                            """)).isOne();
                }
                insertV8Job(connection, "revoked", "NEEDS_REVIEW", true);
                assertBlocked(upgrade, sql, "55000", "unfinished jobs block catalog upgrade");
                assertThat(sql.executeUpdate("UPDATE job_grants SET revoked_at=clock_timestamp()")).isOne();
                insertV8Job(connection, "expired", "NEEDS_REVIEW", true);
                assertBlocked(upgrade, sql, "55000", "unfinished jobs block catalog upgrade");
                assertThat(sql.executeUpdate("""
                        UPDATE job_grants SET expires_at=clock_timestamp()-interval '1 minute'
                        WHERE revoked_at IS NULL
                        """)).isOne();

                try (var writer = DriverManager.getConnection(db.getJdbcUrl(), db.getUsername(), db.getPassword());
                     var pending = writer.createStatement()) {
                    writer.setAutoCommit(false);
                    assertThat(pending.executeUpdate("""
                            UPDATE eval_jobs SET reason_code='pending' WHERE experiment_id='expired'
                            """)).isOne();
                    // A blocking lock would hit statement_timeout (57014), not NOWAIT (55P03).
                    assertBlocked(upgrade, sql, "55P03", "eval_jobs");
                    writer.rollback();
                }
                history = jobHistory(sql);
                assertThat(upgrade.migrate().migrationsExecuted).isOne();
                assertRetiredReviews(sql, history);
                sql.execute("CREATE DATABASE restored");
            }
            dumpAndRestore(db);
            var restored = db.getJdbcUrl().replace("/" + db.getDatabaseName(), "/restored");
            try (var connection = DriverManager.getConnection(restored, db.getUsername(), db.getPassword());
                 var sql = connection.createStatement()) {
                assertRetiredReviews(sql, history);
            }
        }
    }

    private static void insertV8Job(Connection connection, String experiment, String status, boolean granted)
            throws SQLException {
        // Standalone V2 coordinates remain valid in V8. No governed registration is fabricated.
        try (var statement = connection.prepareStatement("""
                WITH scope AS (
                    SELECT gen_random_uuid() registration_id, gen_random_uuid() suite_id,
                           ?::text experiment_id, ?::text status
                ), g AS (
                    INSERT INTO job_grants(grant_id,registration_id,suite_id,expires_at)
                    SELECT gen_random_uuid(),registration_id,suite_id,now()+interval '1 day' FROM scope WHERE ?
                    RETURNING grant_id
                ), a AS (
                    INSERT INTO job_admissions(owner_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                                               experiment_id,plan_ref,plan_digest,execution_policy,expected)
                    SELECT 'fixture',gen_random_uuid(),registration_id,suite_id,gen_random_uuid(),gen_random_uuid(),
                           (SELECT grant_id FROM g),experiment_id,'plan','sha256:'||repeat('a',64),'{}','{}'
                    FROM scope RETURNING *
                ), state AS (
                    SELECT status,status IN ('PREPARING','RUNNING','RECOVERING','PUBLISHING') leased FROM scope
                )
                INSERT INTO eval_jobs(admission_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                                      experiment_id,plan_ref,plan_digest,execution_policy,status,total,completed,
                                      lease_epoch,lease_owner,lease_until)
                SELECT admission_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                       experiment_id,plan_ref,plan_digest,execution_policy,status,1,(status='PUBLISHING')::int,
                       1,CASE WHEN leased THEN 'worker' END,CASE WHEN leased THEN now()+interval '1 hour' END
                FROM a CROSS JOIN state
                """)) {
            statement.setString(1, experiment);
            statement.setString(2, status);
            statement.setBoolean(3, granted);
            assertThat(statement.executeUpdate()).isOne();
        }
    }

    private static String jobHistory(Statement sql) throws SQLException {
        try (var rows = sql.executeQuery("""
                SELECT jsonb_build_array(
                    (SELECT jsonb_agg(j ORDER BY job_id) FROM eval_jobs j),
                    (SELECT jsonb_agg(a ORDER BY admission_id) FROM job_admissions a),
                    (SELECT jsonb_agg(g ORDER BY grant_id) FROM job_grants g))
                """)) {
            assertThat(rows.next()).isTrue();
            return rows.getString(1);
        }
    }

    private static void assertBlocked(Flyway upgrade, Statement sql, String state, String message) throws SQLException {
        var history = jobHistory(sql);
        assertRejected(state, message, upgrade::migrate);
        assertThat(jobHistory(sql)).isEqualTo(history);
        try (var rows = sql.executeQuery("""
                SELECT count(*)=8 AND bool_and(success) AND max(version::int)=8,
                       to_regclass('suite_plans_archive_v8') IS NULL AND to_regclass('suite_plan_batches') IS NULL,
                       (SELECT expected FROM suite_plans WHERE arm_code='A')='{"seed":17}'::jsonb
                FROM flyway_schema_history
                """)) {
            assertThat(rows.next()).isTrue();
            assertThat(rows.getBoolean(1)).isTrue();
            assertThat(rows.getBoolean(2)).isTrue();
            assertThat(rows.getBoolean(3)).isTrue();
        }
    }

    private static void assertRetiredReviews(Statement sql, String history) throws SQLException {
        assertThat(jobHistory(sql)).isEqualTo(history);
        try (var resume = sql.getConnection().prepareStatement(
                "UPDATE eval_jobs SET status='QUEUED' WHERE experiment_id=?")) {
            for (var experiment : List.of("revoked", "expired")) {
                resume.setString(1, experiment);
                assertRejected("23514", "inactive registration cannot resume", resume::executeUpdate);
            }
        }
        assertRejected("23514", "immutable job record", () ->
                sql.executeUpdate("DELETE FROM eval_jobs WHERE experiment_id='expired'"));
        assertRejected("23514", "immutable job record", () ->
                sql.executeUpdate("UPDATE job_grants SET revoked_at=NULL WHERE revoked_at IS NOT NULL"));
        assertRejected("23514", "immutable job record", () ->
                sql.executeUpdate("UPDATE job_grants SET expires_at=now()+interval '2 days' WHERE revoked_at IS NULL"));
        assertRejected("23514", "immutable job record", () ->
                sql.executeUpdate("UPDATE suite_plans_archive_v8 SET expected='{}'"));
        assertRejected("23514", "immutable job record", () -> sql.executeUpdate("""
                INSERT INTO suite_plans_archive_v8 SELECT member_id,'B',expected FROM suite_plans_archive_v8
                """));
        assertThat(jobHistory(sql)).isEqualTo(history);
    }

    static void assertRejected(String state, String message, ThrowingCallable action) {
        assertThatThrownBy(action).satisfies(error -> {
            var cause = NestedExceptionUtils.getMostSpecificCause(error);
            assertThat(cause).isInstanceOf(SQLException.class).hasMessageContaining(message);
            assertThat(((SQLException) cause).getSQLState()).isEqualTo(state);
        });
    }

    private static void insertV8Plan(Statement statement) throws SQLException {
        statement.executeUpdate("""
                WITH s AS (
                    INSERT INTO benchmark_suites(suite_id,suite_key,revision,domain,split,manifest_digest)
                    VALUES(gen_random_uuid(),'old',1,'papers','dev','sha256:'||repeat('c',64)) RETURNING suite_id
                ), f AS (
                    INSERT INTO document_families(family_key,split) VALUES('doc','dev') RETURNING family_key
                ), m AS (
                    INSERT INTO suite_members(suite_id,family_key,release_id,release_digest,source_digest,
                                              mapping_digest,grouping_digest)
                    SELECT suite_id,family_key,'old',d,d,d,d FROM s,f,(SELECT 'sha256:'||repeat('b',64) d) x
                    RETURNING member_id
                )
                INSERT INTO suite_plans(member_id,arm_code,expected)
                SELECT member_id,'A','{"seed":17}'::jsonb FROM m
                """);
    }

    static void dumpAndRestore(PostgreSQLContainer<?> db) throws Exception {
        var dump = db.execInContainer("pg_dump", "-U", db.getUsername(), "-Fc", "-f",
                "/tmp/jobs.dump", db.getDatabaseName());
        assertThat(dump.getExitCode()).as(dump.getStderr()).isZero();
        var restore = db.execInContainer("pg_restore", "-U", db.getUsername(), "--exit-on-error",
                "-d", "restored", "/tmp/jobs.dump");
        assertThat(restore.getExitCode()).as(restore.getStderr()).isZero();
    }
}
