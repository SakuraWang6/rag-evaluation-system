package io.rageval.controlplane.jobs;

import static org.assertj.core.api.Assertions.assertThat;

import com.fasterxml.jackson.databind.ObjectMapper;
import io.rageval.controlplane.security.ExecutionPermit;
import java.time.Instant;
import java.util.UUID;
import org.junit.jupiter.api.Test;

class JobCacheScopeTest {
    private final ObjectMapper mapper = new ObjectMapper();

    private ExecutionPermit permit(String owner, String binding, String digest, boolean formal, boolean granted) {
        var plan = mapper.createObjectNode().put("split", "dev");
        plan.putObject("suite_binding").put("owner_id", binding);
        var policy = mapper.createObjectNode().put("formal_latency", formal).put("cache_policy", "OPT_IN_ENABLED");
        var job = new Job(UUID.randomUUID(), UUID.randomUUID(), UUID.randomUUID(),
                granted ? UUID.randomUUID() : null, owner, "PREPARING", 1, 1, 1, true, true,
                digest, plan, policy, 0, 5, null, "trace");
        return job.permit("ingestion", null, null, null, Instant.now().plusSeconds(20), 1, null);
    }

    @Test
    void onlyTheSameOwnerAndPlanMayShareDeterministicResponses() {
        var first = permit("alice", "alice", "p1", false, false);
        var again = permit("alice", "alice", "p1", false, false);
        assertThat(first.cachePolicy()).isEqualTo("OPT_IN_ENABLED");
        assertThat(first.registrationId()).isNotEqualTo(again.registrationId());
        assertThat(first.authScope()).isEqualTo(again.authScope()).doesNotContain("alice")
                .isNotEqualTo(permit("bob", "bob", "p1", false, false).authScope())
                .isNotEqualTo(permit("alice", "alice", "p2", false, false).authScope());
    }

    @Test
    void missingOrMismatchedBindingFormalLatencyAndSealedGrantsAlwaysDisableReuse() {
        assertThat(permit("alice", null, "p", false, false).cachePolicy()).isEqualTo("DISABLED");
        assertThat(permit("alice", "bob", "p", false, false).cachePolicy()).isEqualTo("DISABLED");
        assertThat(permit("alice", "alice", "p", true, false).cachePolicy()).isEqualTo("DISABLED");
        assertThat(permit("alice", "alice", "p", false, true).cachePolicy()).isEqualTo("DISABLED");
    }
}
