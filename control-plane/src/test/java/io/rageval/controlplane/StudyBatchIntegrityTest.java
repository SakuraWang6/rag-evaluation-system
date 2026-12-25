package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.sql.SQLException;
import java.time.Instant;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.core.NestedExceptionUtils;
import org.springframework.transaction.support.TransactionTemplate;

/** Submit a full synthetic matrix directly to the database, varying just one coordinate. */
class StudyBatchIntegrityTest extends GovernanceSupport {
    private static final int JOBS_IN_BATCH = 9;
    @Autowired TransactionTemplate transactions;
    private UUID approved;

    @BeforeEach
    void approveMatrix() throws Exception {
        var registration = registerStudy("owner", List.of(createSuite("papers", 2), createSuite("finance", 1)));
        approved = UUID.fromString(registration.required("registration_id").asText());
        registration.remove("study_id");
        registration.put("reason", "verify the approved matrix")
                .put("expires_at", Instant.now().plusSeconds(3600).toString());
        var decision = write("reviewer", "approver", "/api/v1/grants", registration, "approve");
        assertThat(decision.status()).as(decision.body().toString()).isEqualTo(200);
        assertThat(count("SELECT count(*) FROM approved_study_plans(?)", approved)).isEqualTo(JOBS_IN_BATCH);
    }

    private void rejected(String change, Runnable work) {
        assertThatThrownBy(() -> transactions.executeWithoutResult(tx -> work.run())).as(change).satisfies(error -> {
            var cause = NestedExceptionUtils.getMostSpecificCause(error);
            assertThat(cause).as(change).isInstanceOf(SQLException.class);
            assertThat(((SQLException) cause).getSQLState()).as(change).isEqualTo("23514");
        });
        assertThat(count("SELECT count(*) FROM job_admissions")).as(change).isZero();
        assertThat(count("SELECT count(*) FROM eval_jobs")).as(change).isZero();
    }

    @Test
    void sealedMetadataAndRegisteredArmsCannotUseStandaloneAdmissions() {
        for (var change : List.of("sealed", "arm")) {
            rejected(change, () -> jdbc.update("""
                    INSERT INTO job_admissions(owner_id,study_id,registration_id,suite_id,member_id,arm_id,
                        experiment_id,plan_ref,plan_digest,execution_policy,expected)
                    SELECT owner_id,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                           CASE WHEN ?='arm' THEN arm_id ELSE gen_random_uuid() END,
                           experiment_id,plan_ref,plan_digest,execution_policy,
                           CASE WHEN ?='sealed' THEN expected ELSE '{"split":"dev"}'::jsonb END
                    FROM approved_study_plans(?) LIMIT 1
                    """, change, change, approved));
        }
    }

    private int admitBatch(String change) {
        return jdbc.update("""
                WITH batch AS (
                    SELECT p.*, CASE WHEN experiment_id='papers-1-B' THEN ? ELSE '' END AS fault
                    FROM approved_study_plans(?) p
                )
                INSERT INTO job_admissions(owner_id,study_id,registration_id,suite_id,member_id,arm_id,grant_id,
                    experiment_id,plan_ref,plan_digest,execution_policy,expected)
                SELECT CASE WHEN fault='owner' THEN 'other' ELSE owner_id END,study_id,registration_id,
                       suite_id,member_id,arm_id,CASE WHEN fault='grant' THEN NULL ELSE grant_id END,
                       experiment_id,plan_ref,plan_digest,
                       CASE WHEN fault='policy' THEN '{}' ELSE execution_policy END,
                       CASE WHEN fault='expected' THEN expected-'seed' ELSE expected END
                FROM batch WHERE fault NOT IN ('missing','mixed')
                UNION ALL
                SELECT owner_id,gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),gen_random_uuid(),
                       gen_random_uuid(),NULL,experiment_id,plan_ref,plan_digest,'{}','{"split":"dev"}'
                FROM batch WHERE fault='mixed'
                """, change, approved);
    }

    @Test
    void oneMissingOrSubstitutedAdmissionRejectsTheEntireMatrix() {
        for (var change : List.of("missing", "mixed", "owner", "grant", "policy", "expected")) {
            rejected(change, () -> admitBatch(change));
        }
        assertThat(admitBatch("")).isEqualTo(JOBS_IN_BATCH);
    }

    private int queue(String change) {
        return jdbc.update("""
                WITH batch AS MATERIALIZED (
                    SELECT a.*,gen_random_uuid() AS job_id,
                           CASE WHEN experiment_id='papers-1-B' THEN ? ELSE '' END AS fault
                    FROM job_admissions a
                ), jobs AS (
                    SELECT b.*,jsonb_set(b.execution_policy,'{index_snapshot,source_job_id}',
                           to_jsonb(s.job_id)) AS policy
                    FROM batch b JOIN batch s ON s.experiment_id=CASE b.fault
                        WHEN 'self' THEN 'papers-1-B' WHEN 'group' THEN 'papers-1-C'
                        WHEN 'member' THEN 'papers-2-A' WHEN 'domain' THEN 'finance-1-A'
                        ELSE b.execution_policy#>>'{index_snapshot,experiment_ids,0}' END
                )
                INSERT INTO eval_jobs(job_id,admission_id,study_id,registration_id,suite_id,member_id,arm_id,
                    grant_id,experiment_id,plan_ref,plan_digest,execution_policy,status,total)
                SELECT job_id,
                       CASE WHEN ?='swap' THEN CASE experiment_id
                           WHEN 'papers-1-A' THEN (SELECT admission_id FROM batch WHERE experiment_id='papers-1-B')
                           WHEN 'papers-1-B' THEN (SELECT admission_id FROM batch WHERE experiment_id='papers-1-A')
                           ELSE admission_id END ELSE admission_id END,
                       study_id,registration_id,suite_id,member_id,
                       CASE WHEN fault='arm' THEN gen_random_uuid() ELSE arm_id END,
                       CASE WHEN fault='grant' THEN NULL ELSE grant_id END,
                       experiment_id,CASE WHEN fault='plan' THEN 'other' ELSE plan_ref END,plan_digest,
                       CASE WHEN fault='policy' THEN policy-'allowed_models'
                            WHEN fault='source' THEN execution_policy ELSE policy END,
                       CASE WHEN fault='status' THEN 'CANCELLED' ELSE 'QUEUED' END,
                       CASE WHEN fault='total' THEN 1 ELSE 10 END
                FROM jobs WHERE fault<>'missing'
                """, change, change);
    }

    @Test
    void allJobsMustMatchTheirAdmissionsAndTheExactApprovedIndexSource() {
        for (var change : List.of("missing", "swap", "grant", "arm", "plan", "total", "status", "policy",
                "source", "self", "group", "member", "domain")) {
            rejected(change, () -> {
                assertThat(admitBatch("")).isEqualTo(JOBS_IN_BATCH);
                queue(change);
            });
        }
        assertThat(admitBatch("")).isEqualTo(JOBS_IN_BATCH);
        assertThat(queue("")).isEqualTo(JOBS_IN_BATCH);
        assertThat(count("""
                SELECT count(*) FROM eval_jobs j JOIN eval_jobs source
                    ON source.job_id::text=j.execution_policy#>>'{index_snapshot,source_job_id}'
                WHERE source.job_id<>j.job_id
                """)).isEqualTo(3);
    }
}
