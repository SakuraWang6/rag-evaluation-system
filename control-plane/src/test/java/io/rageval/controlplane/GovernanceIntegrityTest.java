package io.rageval.controlplane;

import static java.util.UUID.randomUUID;
import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import com.fasterxml.jackson.databind.node.ObjectNode;
import java.sql.SQLException;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.core.NestedExceptionUtils;
import org.springframework.transaction.support.TransactionTemplate;

/** Direct SQL exercises the database protections independently of the HTTP handlers. */
class GovernanceIntegrityTest extends GovernanceSupport {
    @Autowired TransactionTemplate transactions;

    private void violatesConstraint(Runnable work) {
        // Includes failures raised at transaction commit by deferred constraint triggers.
        assertThatThrownBy(() -> transactions.executeWithoutResult(tx -> work.run())).satisfies(error -> {
            var cause = NestedExceptionUtils.getMostSpecificCause(error);
            assertThat(cause).isInstanceOf(SQLException.class);
            assertThat(((SQLException) cause).getSQLState()).isEqualTo("23514");
        });
    }

    private void approve(ObjectNode registration) throws Exception {
        var body = registration.deepCopy().put("reason", "verify database protections")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        body.remove("study_id");
        var response = write("reviewer", "approver", "/api/v1/grants", body, randomUUID().toString());
        assertThat(response.status()).as(response.body().toString()).isBetween(200, 202);
    }

    @Test
    void registrationScopeAndAuditHistoryCannotBeRewrittenOrExpanded() throws Exception {
        var registration = registerStudy("owner", List.of(createSuite("papers", 1)));
        UUID studyId = UUID.fromString(registration.get("study_id").asText());
        UUID id = UUID.fromString(registration.get("registration_id").asText());
        UUID extra = createSuite("extra", 1);
        for (var method : List.of("PATCH", "PUT", "DELETE")) {
            var edit = exchange(method, "/api/v1/registrations/" + id, mapper.createObjectNode(),
                    headers("owner", "researcher"));
            assertThat(edit.status()).isEqualTo(409);
        }
        assertThat(count("SELECT count(*) FROM audit_logs WHERE reason_code='REGISTRATION_IMMUTABLE'")).isEqualTo(3);
        violatesConstraint(() -> jdbc.update("UPDATE experiment_registrations SET manifest='{}'"));
        violatesConstraint(() -> jdbc.update("DELETE FROM experiment_registrations"));
        violatesConstraint(() -> jdbc.update("""
                INSERT INTO study_arms(study_id,arm_code,config_digest) VALUES (?,'D',?)
                """, studyId, EVIDENCE));
        violatesConstraint(() -> jdbc.update("""
                INSERT INTO registration_suites(registration_id,suite_id,pool_id,manifest_digest)
                SELECT ?,suite_id,pool_id,manifest_digest FROM benchmark_suites WHERE suite_id=?
                """, id, extra));
        violatesConstraint(() -> jdbc.update("""
                INSERT INTO registration_decisions(registration_id,decision,decided_by,reason,registration_digest)
                SELECT registration_id,'REJECTED',registered_by,'self decision',registration_digest
                FROM experiment_registrations
                """));
        int events = count("SELECT count(*) FROM audit_logs");
        assertThat(events).isPositive();
        violatesConstraint(() -> jdbc.update("UPDATE audit_logs SET actor_id='other'"));
        violatesConstraint(() -> jdbc.update("DELETE FROM audit_logs"));
        assertThat(count("SELECT count(*) FROM audit_logs")).isEqualTo(events);
        assertThat(count("SELECT count(*) FROM study_arms")).isEqualTo(3);
        assertThat(count("SELECT count(*) FROM registration_suites")).isOne();
    }

    @Test
    void runtimeRoleCanLockWithoutRewritingRegistrationsOrAuditHistory() throws Exception {
        registerStudy("owner", List.of(createSuite("papers", 1)));
        transactions.executeWithoutResult(tx -> {
            tx.setRollbackOnly(); // The disposable role and grants stay local to this test.
            jdbc.execute("CREATE ROLE study_runtime NOLOGIN");
            jdbc.execute("""
                    GRANT SELECT,INSERT ON experiment_registrations,holdout_pools,job_admissions,
                        disclosures,audit_logs TO study_runtime
                    """);
            jdbc.execute("GRANT UPDATE (registration_id) ON experiment_registrations TO study_runtime");
            jdbc.execute("GRANT UPDATE (pool_id) ON holdout_pools TO study_runtime");
            jdbc.execute("GRANT UPDATE (admission_id) ON job_admissions TO study_runtime");
            jdbc.execute("GRANT UPDATE (disclosure_id) ON disclosures TO study_runtime");
            jdbc.execute("SET LOCAL ROLE study_runtime");
            jdbc.execute("SELECT * FROM experiment_registrations FOR UPDATE");
            jdbc.execute("SELECT * FROM holdout_pools FOR UPDATE");
            jdbc.execute("SELECT * FROM job_admissions FOR UPDATE");
            jdbc.execute("SELECT * FROM disclosures FOR SHARE");
            jdbc.execute("""
                    INSERT INTO audit_logs(actor_id,action,decision,reason_code,request_id)
                    VALUES ('runtime','test','ALLOW','OK','local')
                    """);
            assertThat(count("SELECT count(*) FROM audit_logs WHERE actor_id='runtime'")).isOne();
            jdbc.execute("""
                    DO $$
                    BEGIN
                        BEGIN
                            UPDATE experiment_registrations SET registration_id=registration_id;
                            RAISE EXCEPTION 'registration update allowed';
                        EXCEPTION WHEN check_violation THEN NULL;
                        END;
                        BEGIN
                            UPDATE audit_logs SET actor_id='other';
                            RAISE EXCEPTION 'audit update allowed';
                        EXCEPTION WHEN insufficient_privilege THEN NULL;
                        END;
                        BEGIN
                            DELETE FROM audit_logs;
                            RAISE EXCEPTION 'audit delete allowed';
                        EXCEPTION WHEN insufficient_privilege THEN NULL;
                        END;
                        BEGIN
                            TRUNCATE audit_logs;
                            RAISE EXCEPTION 'audit truncate allowed';
                        EXCEPTION WHEN insufficient_privilege THEN NULL;
                        END;
                    END;
                    $$
                    """);
        });
    }

    @ParameterizedTest
    @ValueSource(strings = {"all", "suite", "arm"})
    void incompleteApprovalCannotCommit(String missing) throws Exception {
        var suites = List.of(createSuite("papers", 1), createSuite("finance", 1));
        registerStudy("owner", suites);
        violatesConstraint(() -> {
            jdbc.update("""
                    INSERT INTO registration_decisions(registration_id,decision,decided_by,reason,registration_digest)
                    SELECT registration_id,'APPROVED','reviewer','reviewed',registration_digest
                    FROM experiment_registrations
                    """);
            if (missing.equals("all")) {
                return;
            }
            jdbc.update("""
                    INSERT INTO job_grants(grant_id,registration_id,suite_id,expires_at)
                    SELECT gen_random_uuid(),registration_id,suite_id,now()+interval '1 hour'
                    FROM registration_suites WHERE NOT (? AND suite_id=?)
                    """, missing.equals("suite"), suites.getLast());
            jdbc.update("""
                    INSERT INTO sealed_test_grants(grant_id,registration_id,suite_id,pool_id,batch_slot)
                    SELECT grant_id,registration_id,suite_id,pool_id,1
                    FROM job_grants JOIN registration_suites USING (registration_id,suite_id)
                    """);
            int arms = jdbc.update("""
                    INSERT INTO grant_arms(grant_id,arm_id,pool_id,config_digest,arm_slot)
                    SELECT grant_id,arm_id,pool_id,config_digest,1
                    FROM sealed_test_grants CROSS JOIN study_arms WHERE NOT (suite_id=? AND arm_code='C')
                    """, suites.getLast());
            assertThat(arms).isEqualTo(missing.equals("suite") ? 3 : 5);
        });
        for (String table : List.of("registration_decisions", "job_grants", "sealed_test_grants", "grant_arms")) {
            assertThat(count("SELECT count(*) FROM " + table)).isZero();
        }
    }

    @Test
    void rejectedAndApprovedStudiesCannotGainExtraExecutionGrants() throws Exception {
        UUID suiteId = createSuite("papers", 1);
        UUID extra = createSuite("finance", 1);
        var rejected = registerStudy("first", List.of(suiteId));
        var rejection = write("reviewer", "approver", "/api/v1/registrations/"
                        + rejected.get("registration_id").asText() + "/reject",
                mapper.createObjectNode().put("reason", "invalid")
                        .put("registration_digest", rejected.get("registration_digest").asText()), "reject");
        assertThat(rejection.status()).isBetween(200, 202);
        var accepted = registerStudy("second", List.of(suiteId));
        approve(accepted);
        String insert = """
                INSERT INTO job_grants(grant_id,registration_id,suite_id,expires_at)
                VALUES (gen_random_uuid(),?,?,now()+interval '1 hour')
                """;
        violatesConstraint(() -> jdbc.update(insert, UUID.fromString(rejected.get("registration_id").asText()), suiteId));
        violatesConstraint(() -> jdbc.update(insert, UUID.fromString(accepted.get("registration_id").asText()), extra));
        violatesConstraint(() -> jdbc.update(insert, randomUUID(), extra));
        assertThat(count("SELECT count(*) FROM job_grants")).isOne();
    }

    @Test
    void evenAnApprovedArmCannotOverrideItsPolicy() throws Exception {
        approve(registerStudy("owner", List.of(createSuite("papers", 1))));
        violatesConstraint(() -> jdbc.update("""
                INSERT INTO job_admissions(owner_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                    experiment_id,plan_ref,plan_digest,execution_policy,expected)
                SELECT r.registered_by,r.study_id,r.registration_id,g.suite_id,m.member_id,a.arm_id,g.grant_id,
                    p.expected->>'experiment_id',p.expected->>'plan_ref',p.expected->>'plan_digest','{}',p.expected
                FROM experiment_registrations r JOIN sealed_test_grants g USING (registration_id)
                JOIN study_arms a USING (study_id) JOIN suite_members m USING (suite_id)
                JOIN suite_plans p USING (member_id,arm_code) WHERE a.arm_code='A'
                """));
        assertThat(count("SELECT count(*) FROM job_admissions")).isZero();
    }
}
