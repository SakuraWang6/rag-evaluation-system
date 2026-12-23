package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.digest;
import static io.rageval.controlplane.jobs.Job.field;
import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.stream.StreamSupport;

/** Both services load the same packaged registry. Request data cannot define or relax a role. */
record StudyProtocol(JsonNode definition) {
    private static final String ORIGINAL = "native-context/1";
    private static final JsonNode CATALOG = load();

    private static JsonNode load() {
        try (var stream = StudyProtocol.class.getResourceAsStream("/protocols.json")) {
            return new ObjectMapper().readTree(stream);
        } catch (IOException error) {
            throw new ExceptionInInitializerError(error);
        }
    }

    static StudyProtocol requested(JsonNode request) {
        String version = request.has("protocol_version") ? field(request, "protocol_version") : ORIGINAL;
        require(CATALOG.has(version), 422, "UNSUPPORTED_PROTOCOL");
        return new StudyProtocol(CATALOG.required(version).deepCopy());
    }

    static StudyProtocol frozen(JsonNode analysis) {
        if (!analysis.has("protocol")) {
            return new StudyProtocol(CATALOG.required(ORIGINAL));
        }
        var frozen = analysis.path("protocol");
        require(frozen.equals(CATALOG.path(field(frozen, "version"))), 409, "PROTOCOL_DRIFT");
        return new StudyProtocol(frozen);
    }

    static Set<String> knownCodes() {
        var names = new HashSet<String>();
        CATALOG.forEach(item -> item.required("roles").fieldNames().forEachRemaining(names::add));
        return Set.copyOf(names);
    }

    static boolean supportedMatrix(Set<String> codes) {
        return StreamSupport.stream(CATALOG.spliterator(), false).map(StudyProtocol::new)
                .anyMatch(p -> codes.containsAll(p.pair()) && codes.stream().allMatch(p::supports));
    }

    boolean supports(String code) {
        return definition.required("roles").has(code);
    }

    JsonNode role(String code) {
        require(supports(code), 422, "INVALID_ARM");
        return definition.required("roles").required(code);
    }

    List<String> pair() {
        var names = definition.required("pair");
        return List.of(names.get(0).asText(), names.get(1).asText());
    }

    boolean shared() {
        return definition.required("share_index").booleanValue();
    }

    void validatePair(JsonNode left, JsonNode right) {
        require(digest(left, "comparison_digest").equals(digest(right, "comparison_digest"))
                && shared() == digest(left, "system_digest").equals(digest(right, "system_digest")),
                409, "UNPAIRED_PLAN");
        for (var plan : List.of(left, right)) {
            var role = role(pair().get(plan == left ? 0 : 1));
            require(role.path("mode").equals(plan.path("query_mode"))
                    && (role.has("context") ? role.get("context").equals(plan.path("context_policy"))
                                            : !plan.hasNonNull("context_policy")), 409, "UNPAIRED_PLAN");
        }
        if (!shared()) {
            var a = left.required("research");
            var b = right.required("research");
            require(!a.path("synthetic").asBoolean() && !b.path("synthetic").asBoolean()
                    && !digest(a, "version_digest").equals(digest(b, "version_digest"))
                    && definition.path("treatment").equals(a.path("treatment"))
                    && definition.path("treatment").equals(b.path("treatment")), 409, "VERSION_REQUIRED");
        }
    }
}
