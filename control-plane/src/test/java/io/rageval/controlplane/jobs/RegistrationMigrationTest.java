package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.JobMigrationTest.assertRejected;
import static io.rageval.controlplane.jobs.JobMigrationTest.dumpAndRestore;
import static org.assertj.core.api.Assertions.assertThat;

import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.sql.Statement;
import org.flywaydb.core.Flyway;
import org.junit.jupiter.api.Test;
import org.testcontainers.containers.PostgreSQLContainer;

/** Exercise the actual deferred registration, allocation and admission checks on both sides of V9. */
class RegistrationMigrationTest {
    @Test
    void unpublishedRegistrationsAndOccupiedSlotsSurviveUpgradeAndRestoreWithoutBecomingRunnable() throws Exception {
        try (var db = new PostgreSQLContainer<>("postgres:18-alpine")) {
            db.start();
            var config = Flyway.configure().dataSource(db.getJdbcUrl(), db.getUsername(), db.getPassword());
            config.target("8").load().migrate();
            String history;
            try (var connection = DriverManager.getConnection(db.getJdbcUrl(), db.getUsername(), db.getPassword());
                 var sql = connection.createStatement()) {
                seedV8(connection, sql);
                history = history(sql, "suite_plans");
                assertThat(config.target("9").load().migrate().migrationsExecuted).isOne();
                assertRetired(sql, history);
                sql.execute("CREATE DATABASE restored");
            }
            dumpAndRestore(db);
            var restored = db.getJdbcUrl().replace("/" + db.getDatabaseName(), "/restored");
            try (var connection = DriverManager.getConnection(restored, db.getUsername(), db.getPassword());
                 var sql = connection.createStatement()) {
                assertRetired(sql, history);
            }
        }
    }

    private static void seedV8(Connection connection, Statement sql) throws SQLException {
        connection.setAutoCommit(false);
        sql.executeUpdate("""
                INSERT INTO holdout_pools(pool_key,policy_digest)
                VALUES('synthetic','sha256:'||repeat('1',64))
                """);
        sql.executeUpdate("""
                INSERT INTO benchmark_suites(suite_id,suite_key,revision,domain,split,pool_id,manifest_digest)
                SELECT gen_random_uuid(),'sample',1,'papers','sealed_test',pool_id,'sha256:'||repeat('2',64)
                FROM holdout_pools
                """);
        sql.executeUpdate("""
                INSERT INTO document_families(family_key,split,pool_id)
                SELECT 'family','sealed_test',pool_id FROM holdout_pools
                """);
        sql.executeUpdate("""
                INSERT INTO suite_members(suite_id,family_key,release_id,release_digest,source_digest,
                                          mapping_digest,grouping_digest)
                SELECT suite_id,'family','release',d,d,d,d
                FROM benchmark_suites CROSS JOIN (SELECT 'sha256:'||repeat('3',64) d) x
                """);
        sql.executeUpdate("""
                INSERT INTO suite_plans(member_id,arm_code,expected)
                SELECT member_id,code,jsonb_build_object('experiment_id','legacy-'||code,
                       'plan_ref','plans/'||code||'.json','plan_digest','sha256:'||repeat(lower(code),64))
                FROM suite_members CROSS JOIN (VALUES('A'),('B')) arms(code)
                """);
        sql.executeUpdate("""
                INSERT INTO eval_studies(study_id,owner_id,preview_digest,manifest)
                SELECT gen_random_uuid(),owner_id,'sha256:'||repeat('4',64),jsonb_build_object(
                    'classification','CONFIRMATORY',
                    'analysis','{"protocol":{"version":"native-context/1"},"inference":{"version":"document-bootstrap/1"}}'::jsonb,
                    'arms',jsonb_build_object('A','sha256:'||repeat('5',64),'B','sha256:'||repeat('6',64)),
                    'suites',jsonb_build_array(jsonb_build_object('suite_id',s.suite_id,'pool_id',s.pool_id,
                                                                 'manifest_digest',s.manifest_digest)),
                    'plans',(SELECT jsonb_agg(jsonb_build_object('suite_id',s.suite_id,'member_id',member_id,
                                 'arm_code',arm_code,'expected',expected,'policy','{"concurrency":1}'::jsonb)
                                 ORDER BY arm_code) FROM suite_plans))
                FROM benchmark_suites s
                CROSS JOIN (VALUES('pending'),('rejected'),('approved'),('preview')) owners(owner_id)
                """);
        sql.executeUpdate("""
                INSERT INTO study_arms(study_id,arm_code,config_digest)
                SELECT study_id,key,value FROM eval_studies CROSS JOIN LATERAL jsonb_each_text(manifest->'arms')
                """);
        assertThat(sql.executeUpdate("""
                INSERT INTO experiment_registrations(registration_id,study_id,registered_by,registration_digest,manifest)
                SELECT gen_random_uuid(),study_id,owner_id,preview_digest,manifest
                FROM eval_studies WHERE owner_id <> 'preview'
                """)).isEqualTo(3);
        sql.executeUpdate("""
                INSERT INTO registration_suites(registration_id,suite_id,pool_id,manifest_digest)
                SELECT registration_id,suite_id,pool_id,manifest_digest
                FROM experiment_registrations CROSS JOIN benchmark_suites
                """);
        decide(sql, "rejected", "REJECTED");
        connection.commit();

        // Prove the pending registration could actually have been approved under V8, including deferred checks.
        approve(sql, "pending");
        sql.execute("SET CONSTRAINTS ALL IMMEDIATE");
        connection.rollback();
        approve(sql, "approved");
        connection.commit();
        admit(sql, "A");
        connection.commit();
        // Leave arm A admitted but not queued and arm B not yet admitted.
        admit(sql, "B");
        queue(sql, false);
        sql.execute("SET CONSTRAINTS ALL IMMEDIATE");
        connection.rollback();
        connection.setAutoCommit(true);
    }

    private static void decide(Statement sql, String owner, String decision) throws SQLException {
        try (var insert = sql.getConnection().prepareStatement("""
                INSERT INTO registration_decisions(registration_id,decision,decided_by,reason,registration_digest)
                SELECT registration_id,?,'reviewer','fixture decision',registration_digest
                FROM experiment_registrations WHERE registered_by=?
                """)) {
            insert.setString(1, decision);
            insert.setString(2, owner);
            assertThat(insert.executeUpdate()).isOne();
        }
    }

    private static void approve(Statement sql, String owner) throws SQLException {
        decide(sql, owner, "APPROVED");
        assertThat(sql.executeUpdate("""
                INSERT INTO job_grants(grant_id,registration_id,suite_id,expires_at)
                SELECT gen_random_uuid(),registration_id,suite_id,now()+interval '1 day'
                FROM registration_suites JOIN registration_decisions USING(registration_id)
                WHERE decision='APPROVED'
                """)).isOne();
        assertThat(sql.executeUpdate("""
                INSERT INTO sealed_test_grants(grant_id,registration_id,suite_id,pool_id,batch_slot)
                SELECT grant_id,registration_id,suite_id,pool_id,1
                FROM job_grants JOIN registration_suites USING(registration_id,suite_id)
                """)).isOne();
        assertThat(sql.executeUpdate("""
                INSERT INTO grant_arms(grant_id,arm_id,pool_id,config_digest,arm_slot)
                SELECT grant_id,arm_id,pool_id,config_digest,1 FROM sealed_test_grants
                JOIN experiment_registrations USING(registration_id) JOIN study_arms USING(study_id)
                """)).isEqualTo(2);
    }

    private static void admit(Statement sql, String code) throws SQLException {
        try (var insert = sql.getConnection().prepareStatement("""
                INSERT INTO job_admissions(owner_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                                           experiment_id,plan_ref,plan_digest,execution_policy,expected)
                SELECT registered_by,study_id,registration_id,suite_id,(plan->>'member_id')::uuid,arm_id,grant_id,
                       plan#>>'{expected,experiment_id}',plan#>>'{expected,plan_ref}',plan#>>'{expected,plan_digest}',
                       plan->'policy',plan->'expected'
                FROM sealed_test_grants JOIN experiment_registrations USING(registration_id)
                JOIN study_arms USING(study_id) CROSS JOIN LATERAL jsonb_array_elements(manifest->'plans') p(plan)
                WHERE arm_code=? AND plan->>'arm_code'=arm_code
                """)) {
            insert.setString(1, code);
            assertThat(insert.executeUpdate()).isOne();
        }
    }

    private static void queue(Statement sql, boolean substituteRegistration) throws SQLException {
        try (var insert = sql.getConnection().prepareStatement("""
                INSERT INTO eval_jobs(admission_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                                      experiment_id,plan_ref,plan_digest,execution_policy,status,total)
                SELECT admission_id,study_id,CASE WHEN ? THEN gen_random_uuid() ELSE registration_id END,
                       suite_id,member_id,arm_id,grant_id,experiment_id,plan_ref,plan_digest,execution_policy,'QUEUED',1
                FROM job_admissions WHERE experiment_id='legacy-A'
                """)) {
            insert.setBoolean(1, substituteRegistration);
            assertThat(insert.executeUpdate()).isOne();
        }
    }

    private static String history(Statement sql, String plans) throws SQLException {
        try (var rows = sql.executeQuery("""
                SELECT jsonb_build_array(
                    (SELECT jsonb_agg(p ORDER BY arm_code) FROM %s p),
                    (SELECT jsonb_agg(s ORDER BY study_id) FROM eval_studies s),
                    (SELECT jsonb_agg(a ORDER BY arm_id) FROM study_arms a),
                    (SELECT jsonb_agg(p ORDER BY pool_id) FROM holdout_pools p),
                    (SELECT jsonb_agg(r ORDER BY registration_id) FROM experiment_registrations r),
                    (SELECT jsonb_agg(to_jsonb(s)-'batch_id' ORDER BY registration_id) FROM registration_suites s),
                    (SELECT jsonb_agg(d ORDER BY registration_id) FROM registration_decisions d),
                    (SELECT jsonb_agg(j ORDER BY grant_id) FROM job_grants j),
                    (SELECT jsonb_agg(g ORDER BY grant_id) FROM sealed_test_grants g),
                    (SELECT jsonb_agg(a ORDER BY arm_id) FROM grant_arms a),
                    (SELECT jsonb_agg(a ORDER BY admission_id) FROM job_admissions a))
                """.formatted(plans))) {
            assertThat(rows.next()).isTrue();
            return rows.getString(1);
        }
    }

    private static void assertRetired(Statement sql, String original) throws SQLException {
        assertThat(history(sql, "suite_plans_archive_v8")).isEqualTo(original);
        try (var rows = sql.executeQuery("""
                SELECT (SELECT count(*) FROM registration_suites WHERE batch_id IS NULL),
                       (SELECT count(*) FROM pg_constraint WHERE NOT convalidated AND
                            conname IN ('publication_required','current_protocol_required')),
                       (SELECT count(*) FROM registration_decisions WHERE decision='REJECTED'),
                       (SELECT count(*) FROM job_grants WHERE revoked_at IS NULL AND expires_at>now()),
                       (SELECT count(*) FROM eval_jobs), (SELECT count(*) FROM suite_plan_batches)
                """)) {
            assertThat(rows.next()).isTrue();
            assertThat(rows.getInt(1)).isEqualTo(3);
            assertThat(rows.getInt(2)).isEqualTo(2);
            assertThat(rows.getInt(3)).isOne();
            assertThat(rows.getInt(4)).isOne();
            assertThat(rows.getInt(5)).isZero();
            assertThat(rows.getInt(6)).isZero();
        }
        // Both NOT VALID constraints still apply to new rows, even when the preview predates V9.
        assertRejected("23514", "current_protocol_required", () -> sql.executeUpdate("""
                INSERT INTO experiment_registrations(registration_id,study_id,registered_by,registration_digest,manifest)
                SELECT gen_random_uuid(),study_id,owner_id,preview_digest,manifest
                FROM eval_studies WHERE owner_id='preview'
                """));
        assertRejected("23514", "publication_required", () -> sql.executeUpdate("""
                INSERT INTO registration_suites(registration_id,suite_id,pool_id,manifest_digest)
                SELECT registration_id,suite_id,pool_id,manifest_digest FROM registration_suites
                ON CONFLICT DO NOTHING
                """));
        assertRejected("23514", "unpublished registration", () -> decide(sql, "pending", "APPROVED"));
        assertRejected("23514", "unpublished registration", () -> admit(sql, "B"));
        assertRejected("23514", "unpublished registration", () -> queue(sql, false));
        assertRejected("23514", "job outside its registration", () -> queue(sql, true));
        assertRejected("23514", "immutable job record", () -> sql.executeUpdate("DELETE FROM grant_arms"));
        assertRejected("23514", "immutable job record", () -> sql.executeUpdate("DELETE FROM sealed_test_grants"));
        assertRejected("23514", "immutable job record", () -> sql.executeUpdate("DELETE FROM registration_decisions"));
        assertThat(history(sql, "suite_plans_archive_v8")).isEqualTo(original);

        // An operator can still close an old pending registration by rejection.
        var connection = sql.getConnection();
        connection.setAutoCommit(false);
        decide(sql, "pending", "REJECTED");
        sql.execute("SET CONSTRAINTS ALL IMMEDIATE");
        connection.rollback();
        connection.setAutoCommit(true);
    }
}
