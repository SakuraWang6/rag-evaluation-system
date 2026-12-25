package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.regex.Pattern;

/** Bound the full report and the case index before an execution slot can be allocated. */
final class ReportCapacity {
    static final int MAX_DOMAINS = 16;
    static final int MAX_DOCUMENTS = 12_000;
    static final int MAX_EXECUTIONS = 120_000;
    // Each current role is a fixed, short code. The longest domain is 80 ASCII bytes.
    // Allow 1 KiB per run for the freeze request, 2 KiB per document and
    // 64 KiB per domain for the summary. Case coordinates are added after verification.
    static final int MAX_FREEZE_BYTES = 48 * 1024 * 1024;
    static final int MAX_SUMMARY_BYTES = 32 * 1024 * 1024;
    // Bound the canonical input before writing the JSONB registration.
    static final int MAX_MANIFEST_BYTES = 128 * 1024 * 1024;
    private static final Pattern ID = Pattern.compile("[A-Za-z0-9_-]{1,128}");

    private ReportCapacity() {}

    private static long executions(JsonNode plan) {
        var cases = plan.path("case_ids");
        var repetitions = plan.path("repetitions");
        return cases.isArray() && repetitions.isInt() && repetitions.intValue() > 0
                ? (long) cases.size() * repetitions.intValue() : 0;
    }

    /** Never expose an unbounded or inconsistent total from an incompatible registration. */
    static int historicalQueries(JsonNode manifest) {
        var count = manifest.path("queries");
        var plans = manifest.path("plans");
        if (!count.isIntegralNumber() || !count.canConvertToInt() || count.intValue() < 1
                || count.intValue() > MAX_EXECUTIONS || !plans.isArray()) {
            return 0;
        }
        long remaining = count.longValue();
        for (var item : plans) {
            long size = executions(item.path("expected"));
            if (size < 1 || size > remaining) {
                return 0;
            }
            remaining -= size;
        }
        return remaining == 0 ? count.intValue() : 0;
    }

    static void check(JsonNode manifest) {
        var plans = manifest.path("plans");
        int arms = manifest.path("arms").size();
        int domains = manifest.at("/analysis/inference/domains").size();
        require(plans.isArray() && !plans.isEmpty() && manifest.path("arms").isObject(),
                409, "INCOMPLETE_MATRIX");
        require(arms >= 2 && arms <= 4 && domains <= MAX_DOMAINS && plans.size() <= arms * MAX_DOCUMENTS
                        && manifest.path("suites").size() <= MAX_DOCUMENTS,
                422, "REPORT_CAPACITY_EXCEEDED");
        long executions = 0;
        for (var item : plans) {
            var plan = item.path("expected");
            long size = executions(plan);
            require(size > 0, 422, "INVALID_PLAN");
            executions += size;
            require(executions <= MAX_EXECUTIONS, 422, "REPORT_CAPACITY_EXCEEDED");
            checkKey(plan.path("experiment_id"));
            plan.path("case_ids").forEach(ReportCapacity::checkKey);
        }
    }

    static void checkManifestSize(int length) {
        require(length <= MAX_MANIFEST_BYTES, 422, "REPORT_CAPACITY_EXCEEDED");
    }

    static boolean validId(String id) {
        return id != null && ID.matcher(id).matches();
    }

    private static void checkKey(JsonNode id) {
        require(validId(id.textValue()), 422, "INVALID_REPORT_IDENTIFIER");
    }
}
