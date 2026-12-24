package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import io.rageval.controlplane.jobs.StudyApproval.State;
import java.time.Instant;
import java.util.Set;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.EnumSource;
import org.junit.jupiter.params.provider.ValueSource;

class StudyApprovalTest {
    private static final Instant DEADLINE = Instant.parse("2099-01-01T00:00:00Z");

    @ParameterizedTest
    @EnumSource(State.class)
    void onlyApprovalCanExposeTheDeadlineBeforeStart(State state) {
        var approval = new StudyApproval(state, "PENDING", DEADLINE);
        var safe = approval.describe(JsonNodeFactory.instance.objectNode(), null);
        assertThat(safe.required("approval_status").asText()).isEqualTo(state.name());
        assertThat(safe.required("can_start").booleanValue()).isEqualTo(state == State.APPROVED);
        assertThat(safe.has("start_before")).isEqualTo(state == State.APPROVED);
        assertThat(approval.subscriptionAllowed()).isEqualTo(
                !Set.of(State.REVOKED, State.EXPIRED, State.UNAVAILABLE).contains(state));
    }

    @ParameterizedTest
    @ValueSource(strings = {"QUEUED", "PREPARING", "RUNNING", "PUBLISHING", "NEEDS_REVIEW", "STOPPED",
            "STOPPED_PENDING_REVIEW", "COMPLETED", "FAILED"})
    void anExistingBatchOrCancellationNeverLooksStartable(String status) {
        var approval = new StudyApproval(State.APPROVED, status, DEADLINE);
        assertThat(approval.requiresPlanCheck()).isFalse();
        var result = approval.describe(JsonNodeFactory.instance.objectNode(), "PROTOCOL_DRIFT");
        assertThat(result.path("can_start").booleanValue()).isFalse();
        assertThat(result.has("start_before")).isFalse();
        assertThat(result.has("start_conflict")).isFalse();
    }

    @Test
    void approvalWithoutADeadlineCannotStart() {
        assertThat(new StudyApproval(State.APPROVED, "PENDING", null).requiresPlanCheck()).isFalse();
    }

    @Test
    void anApprovedConflictDoesNotExposeADeadlineOrChangeTheDecision() {
        var approval = new StudyApproval(State.APPROVED, "PENDING", DEADLINE);
        var result = approval.describe(JsonNodeFactory.instance.objectNode(), "INVALID_INFERENCE_PLAN");
        assertThat(result.required("approval_status").asText()).isEqualTo("APPROVED");
        assertThat(result.required("can_start").booleanValue()).isFalse();
        assertThat(result.required("start_conflict").asText()).isEqualTo("INVALID_INFERENCE_PLAN");
        assertThat(result.has("start_before")).isFalse();
        assertThat(approval.subscriptionAllowed()).isTrue();
    }
}
