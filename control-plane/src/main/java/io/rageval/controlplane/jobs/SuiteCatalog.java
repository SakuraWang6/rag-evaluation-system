package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.io.IOException;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CancellationException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;

/** Freeze verified catalog references. No caller-supplied membership, pool or plan bytes. */
@Component
class SuiteCatalog {
    private static final Set<String> ARM_CODES = StudyProtocol.knownCodes();
    private final JobStore store;
    private final JdbcTemplate jdbc;
    private final PythonClient python;

    SuiteCatalog(JobStore store, PythonClient python) {
        this.store = store;
        this.jdbc = store.jdbc;
        this.python = python;
    }

    record PreparedSuite(ObjectNode suite, String batchDigest, int planCount,
                         Map<String, Map<String, ObjectNode>> byRelease) {}

    @Transactional(propagation = Propagation.NEVER)
    PreparedSuite prepare(JsonNode body) {
        String key = field(body, "suite_key");
        String digest = pin(body, "manifest_digest");
        JsonNode revision = body.path("revision");
        JsonNode plans = body.path("plans");
        require(body.size() == 4 && revision.isInt() && revision.intValue() > 0 && plans.isArray(),
                422, "INVALID_SUITE");
        try {
            var suite = python.resolveSuite(key, revision.intValue(), digest.substring("sha256:".length()));
            require(key.equals(field(suite, "suite_key")) && revision.equals(suite.path("revision"))
                    && digest.equals(pin(suite, "manifest_digest")), 409, "SUITE_DRIFT");
            return resolvePlans(suite, plans);
        } catch (IOException | CancellationException unavailable) {
            throw new GatewayException(503, "ENGINE_UNAVAILABLE");
        }
    }

    @Transactional(propagation = Propagation.MANDATORY)
    ObjectNode create(UUID batchId, boolean replay, PreparedSuite batch) {
        if (replay) {
            return receipt(batchId);
        }
        require(batch != null, 409, "SUITE_DRIFT");
        var suite = batch.suite();
        String key = field(suite, "suite_key");
        String digest = pin(suite, "manifest_digest");
        int revision = suite.required("revision").intValue();

        // Serialize first contact of a source across suites, even if two callers supplied
        // different family keys. No engine I/O or quota allocation while holding this lock.
        jdbc.execute("SELECT pg_advisory_xact_lock(9823415)");
        String split = field(suite, "split");
        String source = field(suite, "source_dataset");
        require(Set.of("qasper", "tatqa").contains(source)
                && suite.path("synthetic_source").isBoolean(), 409, "UNVERIFIED_SOURCE");
        UUID candidate = UUID.randomUUID();
        UUID pool = bindPool(suite, split);
        boolean first = jdbc.update("""
                INSERT INTO benchmark_suites (suite_id,suite_key,revision,domain,split,pool_id,manifest_digest)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING
                """, candidate, key, revision, field(suite, "domain"), split, pool, digest) == 1;
        UUID suiteId = candidate;
        Map<String, UUID> memberIds;
        if (!first) {
            var existing = jdbc.queryForList("""
                    SELECT suite_id FROM benchmark_suites WHERE suite_key=? AND revision=?
                    AND manifest_digest=? AND split=? AND domain=? AND pool_id IS NOT DISTINCT FROM ?
                    """, UUID.class, key, revision, digest, split, field(suite, "domain"), pool);
            require(existing.size() == 1, 409, "SUITE_CONFLICT");
            suiteId = existing.getFirst();
            memberIds = verifyMembers(suiteId, suite);
        } else {
            memberIds = bindMembers(suiteId, split, pool, suite.required("members"));
        }
        require(jdbc.update("""
                INSERT INTO suite_plan_batches (batch_id,suite_id,batch_digest,plan_count,source_dataset,synthetic_source)
                VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING
                """, batchId, suiteId, batch.batchDigest(), batch.planCount(), source,
                suite.required("synthetic_source").booleanValue()) == 1, 409, "SUITE_CONFLICT");
        var rows = new ArrayList<PlanRow>(batch.planCount());
        for (var member : suite.path("members")) {
            String release = field(member, "release_id");
            var memberId = memberIds.get(release);
            batch.byRelease().get(release).forEach((arm, expected) ->
                    rows.add(new PlanRow(memberId, arm, expected, rows.size() + 1)));
        }
        insertPlans(suiteId, batchId, rows);
        // A fresh curator registry cannot relabel a family already published here.
        require(!jdbc.queryForObject("""
                SELECT EXISTS (
                    SELECT FROM suite_members current_member
                    JOIN suite_members prior USING (family_key)
                    JOIN suite_plan_batches b ON b.suite_id=prior.suite_id
                    WHERE current_member.suite_id=? AND (b.source_dataset<>? OR b.synthetic_source<>?)
                )
                """, Boolean.class, suiteId, source, suite.get("synthetic_source").booleanValue()),
                409, "FAMILY_SOURCE_CONFLICT");
        return receipt(batchId);
    }

    private record PlanRow(UUID member, String code, ObjectNode expected, int position) {}

    private void insertPlans(UUID suite, UUID batch, List<PlanRow> rows) {
        jdbc.batchUpdate("""
                INSERT INTO suite_plans (suite_id,batch_id,member_id,arm_code,expected,position)
                VALUES (?,?,?,?,?::jsonb,?)
                """, rows, 512, (ps, row) -> {
            ps.setObject(1, suite);
            ps.setObject(2, batch);
            ps.setObject(3, row.member());
            ps.setString(4, row.code());
            ps.setString(5, row.expected().toString());
            ps.setInt(6, row.position());
        });
    }

    private PreparedSuite resolvePlans(ObjectNode suite, JsonNode plans)
            throws IOException {
        var members = suite.path("members");
        String split = field(suite, "split");
        var batches = new HashSet<String>();
        require(members.isArray() && !members.isEmpty() && plans.size() >= 2L * members.size()
                && plans.size() <= (long) ARM_CODES.size() * members.size(), 422, "INVALID_ARM_COVERAGE");
        var byRelease = new LinkedHashMap<String, Map<String, ObjectNode>>();
        var experiments = new LinkedHashSet<String>();
        for (var reference : plans) {
            String experiment = field(reference, "experiment_id");
            String arm = field(reference, "arm_code");
            require(reference.size() == 2 && ARM_CODES.contains(arm) && experiments.add(experiment),
                    422, "INVALID_PLAN_REFERENCE");
        }
        python.resolveEach(List.copyOf(experiments), List.of(field(suite, "manifest_digest")), (index, plan) -> {
            var reference = plans.get(index);
            String experiment = field(reference, "experiment_id");
            String arm = field(reference, "arm_code");
            require(experiment.equals(field(plan, "experiment_id")) && split.equals(field(plan, "split")),
                    409, "PLAN_DRIFT");
            var binding = plan.path("suite_binding");
            require(binding.isObject() && field(suite, "suite_key").equals(field(binding, "suite_key"))
                    && suite.path("revision").equals(binding.path("revision"))
                    && suite.path("manifest_digest").equals(binding.path("manifest_digest"))
                    && arm.equals(field(binding, "arm_code")), 409, "SUITE_BINDING_DRIFT");
            // A complete publication may include reference arms omitted from a particular study.
            require(binding.path("plan_count").isInt() && binding.get("plan_count").intValue() == plans.size(),
                    409, "INCOMPLETE_PLAN_BATCH");
            batches.add(Job.digest(binding, "batch_digest"));
            require(batches.size() == 1, 409, "MIXED_PLAN_BATCH");
            Job.digest(plan, "plan_digest");
            Job.digest(plan, "system_digest");
            Job.digest(plan, "config_digest");
            field(plan, "plan_ref");
            var arms = byRelease.computeIfAbsent(field(plan, "release_id"), ignored -> new LinkedHashMap<>());
            require(arms.putIfAbsent(arm, plan) == null, 422, "DUPLICATE_ARM");
        });
        Set<String> codes = byRelease.values().iterator().next().keySet();
        require(byRelease.size() == members.size() && StudyProtocol.supportedMatrix(codes),
                422, "INVALID_ARM_COVERAGE");
        var families = new HashSet<String>();
        var releases = new HashSet<String>();
        for (var member : members) {
            String release = field(member, "release_id");
            require(families.add(field(member, "family_key")) && releases.add(release), 409, "DUPLICATE_MEMBER");
            var arms = byRelease.get(release);
            require(arms != null && codes.equals(arms.keySet()), 422, "INVALID_ARM_COVERAGE");
            for (var plan : arms.values()) {
                require(pin(member, "release_digest").equals(pin(plan, "release_digest"))
                        && pin(member, "source_digest").equals(pin(plan, "source_sha256")), 409, "RELEASE_DRIFT");
            }
        }
        return new PreparedSuite(suite, batches.iterator().next(), plans.size(), byRelease);
    }

    private Map<String, UUID> verifyMembers(UUID suiteId, JsonNode suite) {
        var verified = new LinkedHashMap<String, UUID>();
        var members = suite.path("members");
        require(members.isArray() && !members.isEmpty() && jdbc.queryForObject(
                "SELECT count(*) FROM suite_members WHERE suite_id=?", Integer.class, suiteId) == members.size(),
                409, "SUITE_DRIFT");
        require(!jdbc.queryForObject("""
                SELECT EXISTS (SELECT FROM suite_plan_batches WHERE suite_id=? AND
                    (source_dataset IS DISTINCT FROM ? OR synthetic_source IS DISTINCT FROM ?))
                """, Boolean.class, suiteId, suite.path("source_dataset").textValue(),
                suite.path("synthetic_source").booleanValue()),
                409, "SUITE_DRIFT");
        var stored = new HashMap<String, Map<String, Object>>();
        jdbc.queryForList("SELECT * FROM suite_members WHERE suite_id=?", suiteId)
                .forEach(row -> stored.put(row.get("release_id").toString(), row));
        for (var member : members) {
            String release = field(member, "release_id");
            var row = stored.remove(release);
            require(row != null && field(member, "family_key").equals(row.get("family_key")), 409, "SUITE_DRIFT");
            for (var key : List.of("release_digest", "source_digest", "mapping_digest", "grouping_digest")) {
                require(pin(member, key).equals(row.get(key)), 409, "SUITE_DRIFT");
            }
            verified.put(release, (UUID) row.get("member_id"));
        }
        return verified;
    }

    // Re-resolve the complete suite so a newly discovered historical link cannot be bypassed
    // through an already published plan or an older registration.
    // Published catalog rows are immutable. Approval checks can release JDBC before calling Python.
    void verify(JsonNode frozen, boolean rehearsal) throws IOException {
        UUID id = Job.uuid(frozen, "suite_id");
        UUID batch = Job.uuid(frozen, "batch_id");
        var rows = jdbc.queryForList("""
                SELECT s.suite_key,s.revision,s.domain,s.split,s.manifest_digest,p.pool_key,p.policy_digest,
                       b.source_dataset,b.synthetic_source FROM benchmark_suites s JOIN holdout_pools p USING(pool_id)
                JOIN suite_plan_batches b USING(suite_id) WHERE s.suite_id=? AND s.pool_id=? AND b.batch_id=?
                """, id, Job.uuid(frozen, "pool_id"), batch);
        require(rows.size() == 1, 409, "SUITE_DRIFT");
        var row = rows.getFirst();
        String key = row.get("suite_key").toString();
        int revision = (int) row.get("revision");
        String digest = pin(frozen, "manifest_digest");
        var suite = python.resolveSuite(key, revision, digest.substring("sha256:".length()));
        require(key.equals(field(suite, "suite_key")) && suite.path("revision").asInt() == revision
                && digest.equals(pin(suite, "manifest_digest")) && digest.equals(row.get("manifest_digest"))
                && row.get("domain").equals(field(suite, "domain")) && row.get("domain").equals(field(frozen, "domain"))
                && row.get("split").equals(field(suite, "split")) && row.get("pool_key").equals(field(suite, "pool_key"))
                && row.get("policy_digest").equals(pin(suite, "policy_digest"))
                && row.get("source_dataset").equals(suite.path("source_dataset").textValue())
                && frozen.path("source_dataset").equals(suite.path("source_dataset"))
                && suite.path("synthetic_source").isBoolean() && suite.get("synthetic_source").asBoolean() == rehearsal
                && frozen.path("synthetic_source").equals(suite.path("synthetic_source"))
                && row.get("synthetic_source").equals(rehearsal)
                && frozen.path("family_count").isInt() && frozen.get("family_count").asInt() == suite.path("members").size(),
                409, "SUITE_DRIFT");
        verifyMembers(id, suite);
    }

    private UUID bindPool(JsonNode suite, String split) {
        if (split.equals("dev")) {
            require(!suite.hasNonNull("pool_key") && !suite.hasNonNull("policy_digest"), 409, "INVALID_POOL");
            return null;
        }
        require(split.equals("sealed_test"), 422, "INVALID_SPLIT");
        String key = field(suite, "pool_key");
        String policy = pin(suite, "policy_digest");
        jdbc.update("""
                INSERT INTO holdout_pools (pool_key, policy_digest) VALUES (?,?) ON CONFLICT (pool_key) DO NOTHING
                """, key, policy);
        var matches = jdbc.queryForList("SELECT pool_id FROM holdout_pools WHERE pool_key=? AND policy_digest=?",
                UUID.class, key, policy);
        require(matches.size() == 1, 409, "POOL_POLICY_DRIFT");
        return matches.getFirst();
    }

    private Map<String, UUID> bindMembers(UUID suite, String split, UUID pool, JsonNode members) {
        var ids = new LinkedHashMap<String, UUID>();
        var rows = store.mapper.createArrayNode();
        var sources = new HashSet<String>();
        for (var member : members) {
            String release = field(member, "release_id");
            UUID id = UUID.randomUUID();
            String source = pin(member, "source_digest");
            require(sources.add(source), 409, "FAMILY_CONFLICT");
            ids.put(release, id);
            rows.addObject().put("member_id", id.toString()).put("family_key", field(member, "family_key"))
                    .put("release_id", release).put("source_digest", source)
                    .put("release_digest", pin(member, "release_digest")).put("mapping_digest", pin(member, "mapping_digest"))
                    .put("grouping_digest", pin(member, "grouping_digest"));
        }
        String json = rows.toString();
        jdbc.update("""
                INSERT INTO document_families (family_key,split,pool_id)
                SELECT family_key,?,? FROM jsonb_to_recordset(?::jsonb) AS m(family_key text)
                ON CONFLICT (family_key) DO NOTHING
                """, split, pool, json);
        // The catalog lock serializes other publications. Reject every row
        // if a prior release or source would acquire a different identity.
        int count = jdbc.update("""
                INSERT INTO suite_members(member_id,suite_id,family_key,release_id,release_digest,source_digest,
                                          mapping_digest,grouping_digest)
                SELECT m.member_id,?,m.family_key,m.release_id,m.release_digest,m.source_digest,
                       m.mapping_digest,m.grouping_digest
                FROM jsonb_to_recordset(?::jsonb) AS m(member_id uuid,family_key text,release_id text,
                    release_digest text,source_digest text,mapping_digest text,grouping_digest text)
                JOIN document_families f USING(family_key)
                WHERE f.split=? AND f.pool_id IS NOT DISTINCT FROM ?
                  AND NOT EXISTS (SELECT FROM suite_members old WHERE old.release_id=m.release_id
                      AND (old.family_key,old.release_digest,old.source_digest)
                         <>(m.family_key,m.release_digest,m.source_digest))
                  AND NOT EXISTS (SELECT FROM suite_members old WHERE old.source_digest=m.source_digest
                      AND old.family_key<>m.family_key)
                """, suite, json, split, pool);
        require(count == members.size(), 409, "FAMILY_CONFLICT");
        return ids;
    }

    @Transactional(propagation = Propagation.MANDATORY)
    ObjectNode available() {
        var result = store.mapper.createObjectNode();
        var items = result.putArray("items");
        jdbc.query("""
                SELECT s.suite_id,s.revision,s.domain,s.split,
                       (SELECT count(*) FROM suite_members m WHERE m.suite_id=s.suite_id),
                       jsonb_agg(b.batch_id ORDER BY b.published_at,b.batch_id)
                FROM benchmark_suites s JOIN suite_plan_batches b USING (suite_id)
                GROUP BY s.suite_id ORDER BY s.frozen_at DESC,s.suite_id
                """, rs -> {
            items.addObject().put("suite_id", rs.getString(1)).put("revision", rs.getInt(2))
                    .put("domain", rs.getString(3)).put("split", rs.getString(4)).put("member_count", rs.getInt(5))
                    .set("batch_ids", store.json(rs.getString(6)));
        });
        return result;
    }

    @Transactional(propagation = Propagation.MANDATORY)
    ObjectNode summary(UUID id) {
        var summary = details(id);
        var batches = summary.putArray("batch_ids");
        jdbc.queryForList("""
                SELECT batch_id FROM suite_plan_batches WHERE suite_id=? ORDER BY published_at,batch_id
                """, UUID.class, id).forEach(batch -> batches.add(batch.toString()));
        return summary;
    }

    private ObjectNode receipt(UUID batch) {
        var ids = jdbc.queryForList("SELECT suite_id FROM suite_plan_batches WHERE batch_id=?", UUID.class, batch);
        require(ids.size() == 1, 404, "SUITE_NOT_FOUND");
        return details(ids.getFirst()).put("batch_id", batch.toString());
    }

    private ObjectNode details(UUID id) {
        var rows = jdbc.query("""
                SELECT s.manifest_digest,s.domain,s.split,count(*) FROM benchmark_suites s
                JOIN suite_members m USING (suite_id) WHERE s.suite_id=? GROUP BY s.suite_id
                """, (rs, n) -> store.mapper.createObjectNode().put("suite_id", id.toString())
                .put("manifest_digest", rs.getString(1)).put("domain", rs.getString(2))
                .put("split", rs.getString(3)).put("member_count", rs.getInt(4)), id);
        require(rows.size() == 1, 404, "SUITE_NOT_FOUND");
        return rows.getFirst();
    }

    // Python's suite registry uses raw hex, unlike the plan and PostgreSQL digest domains.
    static String pin(JsonNode value, String name) {
        String digest = field(value, name);
        return digest.matches("[0-9a-f]{64}") ? "sha256:" + digest : Job.digest(value, name);
    }
}
