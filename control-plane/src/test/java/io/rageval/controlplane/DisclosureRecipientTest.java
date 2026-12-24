package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

class DisclosureRecipientTest extends GovernanceSupport {
    private static final String CONDITION = "If-Disclosure-Recipient";
    private static final String PRINCIPAL = "team +!()'*/%,:@~";
    private static final String ENCODED = "team%20%2B%21%28%29%27%2A%2F%25%2C%3A%40~";
    private final String path = "/api/v1/disclosures?study_id=" + study;

    @Override
    void setupEngine() throws Exception {
        ENGINE.stop();
    }

    @Test
    void matchingConditionKeepsTheLegacyResponseAndCannotSupplyAnIdentity() throws Exception {
        var researcher = headers(PRINCIPAL, "researcher");
        var plain = exchange("GET", path, null, researcher);
        assertThat(plain.status()).isEqualTo(200);
        researcher.put(CONDITION, ENCODED);
        var verified = exchange("GET", path, null, researcher);
        assertThat(verified.status()).isEqualTo(200);
        assertThat(verified.body()).isEqualTo(plain.body());
        assertThat(verified.body().toString()).isEqualTo("{\"items\":[]}");
        assertThat(verified.headers().firstValue(CONDITION)).isEmpty();
        assertThat(exchange("GET", path, null, Map.of(CONDITION, ENCODED)).status()).isEqualTo(401);
        var wrongRole = headers(PRINCIPAL, "approver");
        wrongRole.put(CONDITION, ENCODED);
        assertThat(exchange("GET", path, null, wrongRole).status()).isEqualTo(403);
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='disclosure.list' AND decision='ALLOW'"))
                .isEqualTo(2);
    }

    @Test
    void rejectsTheMiddleRequestWhenTheSameUserReturnsBeforeTheNextSessionCheck() throws Exception {
        var original = headers("original-user", "researcher");
        var other = headers("different-user", "researcher");
        other.put(CONDITION, "original-user");
        var before = exchange("GET", "/api/v1/session", null, original);
        var denied = exchange("GET", path, null, other);
        var after = exchange("GET", "/api/v1/session", null, original);
        assertThat(before.body().required("subject_id").asText()).isEqualTo("original-user");
        assertThat(after.body()).isEqualTo(before.body());
        assertThat(denied.status()).isEqualTo(412);
        assertThat(denied.body().required("code").asText()).isEqualTo("PRECONDITION_FAILED");
        assertThat(denied.body().toString()).doesNotContain("items", "original-user", "different-user");
        assertThat(denied.headers().firstValue(CONDITION)).isEmpty();
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE action='disclosure.list' AND decision='DENY'
                AND reason_code='PRECONDITION_FAILED' AND resource_id=? AND actor_id='different-user'
                AND request_id=?
                """, study, denied.header("X-Trace-Id"))).isOne();
        assertThat(count("SELECT count(*) FROM audit_logs WHERE action='disclosure.list'")).isOne();
    }

    @Test
    void rejectsEmptyRepeatedCombinedAndNoncanonicalConditions() throws Exception {
        var researcher = headers(PRINCIPAL, "researcher");
        var invalid = List.of("", "%", "%GG", "*", PRINCIPAL, ENCODED + "," + ENCODED,
                ENCODED.replace("%20", "+"), ENCODED.replace("%2F", "%2f"), "%74" + ENCODED.substring(1));
        for (String value : invalid) {
            researcher.put(CONDITION, value);
            assertThat(exchange("GET", path, null, researcher).status()).as(value).isEqualTo(412);
        }
        researcher.put(CONDITION, ENCODED);
        // HttpClient appends both values to the same case-insensitive header.
        researcher.put("if-disclosure-recipient", ENCODED);
        assertThat(exchange("GET", path, null, researcher).status()).isEqualTo(412);
        assertThat(count("""
                SELECT count(*) FROM audit_logs WHERE action='disclosure.list' AND decision='DENY'
                AND actor_id=? AND reason_code='PRECONDITION_FAILED'
                """, PRINCIPAL)).isEqualTo(invalid.size() + 1);
    }
}
