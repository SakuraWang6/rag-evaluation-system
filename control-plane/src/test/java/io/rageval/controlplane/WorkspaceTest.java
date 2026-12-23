package io.rageval.controlplane;

import static org.assertj.core.api.Assertions.assertThat;

import java.nio.file.Path;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Qualifier;
import org.springframework.web.servlet.mvc.method.annotation.RequestMappingHandlerMapping;

class WorkspaceTest extends GovernanceSupport {
    @Autowired @Qualifier("requestMappingHandlerMapping")
    RequestMappingHandlerMapping routes;

    @Test
    void servesAllManagedWebUiRoutes() throws Exception {
        var known = new HashSet<String>();
        routes.getHandlerMethods().keySet().forEach(mapping ->
                mapping.getMethodsCondition().getMethods().forEach(method ->
                        mapping.getPatternValues().forEach(path -> known.add(method + " " + path))));
        var contract = mapper.readTree(Path.of("../contracts/webui-critical-api.json").toFile());
        var ids = new HashSet<String>();
        for (var operation : contract.required("managed_operations")) {
            assertThat(ids.add(operation.required("id").asText())).isTrue();
            assertThat(known).contains(operation.required("method").asText() + " "
                    + operation.required("server_path").asText());
        }
        assertThat(ids).contains("session", "studies", "studyEvents", "runEvents", "inspect", "report", "audit");
    }

    @Test
    void diagnosticsAreOffByDefaultEvenWithGovernance() {
        routes.getHandlerMethods().keySet().forEach(mapping ->
                assertThat(mapping.getPatternValues()).noneMatch(path -> path.contains("/diagnostics/")));
    }

    @Test
    void identityCanOnlyComeFromATrustedProxyAndNavigationIsScoped() throws Exception {
        String session = "/api/v1/session";
        var forged = Map.of("X-Principal-Id", "owner", "X-Role", "approver");
        assertThat(exchange("GET", session, null, forged).status()).isEqualTo(401);
        assertThat(exchange("GET", session, null, headers("owner", "admin")).status()).isEqualTo(403);
        for (String role : List.of("researcher", "approver", "custodian")) {
            var me = exchange("GET", session, null, headers("owner", role));
            assertThat(me.status()).isEqualTo(200);
            assertThat(me.headers().firstValue("Cache-Control")).contains("no-store");
            assertThat(me.body()).isEqualTo(mapper.valueToTree(Map.of("role", role, "subject_id", "owner")));
        }
        var registration = registerStudy("owner", List.of(createSuite("sensitive", 1)));
        String history = "/api/v1/registration-history";
        String studies = "/api/v1/studies";
        assertThat(exchange("GET", history, null, headers("owner", "researcher")).status()).isEqualTo(403);
        assertThat(exchange("GET", studies, null, headers("other", "custodian")).status()).isEqualTo(403);
        var foreign = exchange("GET", studies, null, headers("other", "researcher"));
        assertThat(foreign.body().required("items").size()).isZero();
        var mine = exchange("GET", studies, null, headers("owner", "researcher")).body().required("items");
        assertThat(mine.size()).isOne();
        assertThat(mine.get(0)).isEqualTo(mapper.createObjectNode()
                .put("study_id", registration.required("study_id").asText()).put("owned", true));
        var entry = exchange("GET", history, null, headers("reviewer", "approver")).body().required("items").get(0);
        assertThat(entry.required("registered_by").asText()).isEqualTo("owner");
        assertThat(entry.required("decision").asText()).isEqualTo("PENDING");
        assertThat(entry.required("reports_available").asBoolean()).isFalse();
        assertThat(entry.toString()).doesNotContain("sensitive", "digest", "arm_code");
    }
}
