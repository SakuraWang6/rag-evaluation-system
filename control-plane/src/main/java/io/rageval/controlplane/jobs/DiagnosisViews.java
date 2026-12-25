package io.rageval.controlplane.jobs;

import static io.rageval.controlplane.jobs.Job.require;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import io.rageval.controlplane.api.GatewayException;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.function.Function;

/** Deterministic observations from disclosed report fields. Never interpret
 * questions, answers, snippets or document metadata as tool instructions. */
final class DiagnosisViews {
    private static final int RUNS = 8;
    private static final int EVIDENCE_LIMIT = 2;
    private static final Set<String> STAGES = Set.of("candidate", "ranked", "context");
    private static final Set<String> STATUS = Set.of("observed", "unsupported", "unobserved", "failed", "corrupted");
    private static final Set<String> COMPLETENESS = Set.of("complete", "partial", "truncated", "unknown");

    private DiagnosisViews() {}

    static ObjectNode project(String tool, JsonNode plan, List<ObjectNode> views, Function<String, String> digest) {
        var result = object().put("tool", tool).put("visibility", "DISCLOSED")
                .put("study_id", Job.uuid(plan, "study_id").toString())
                .put("report_digest", Job.digest(plan, "report_digest"));
        return switch (tool) {
            case "runs", "compare" -> summaries(result, plan, views.getFirst(), digest);
            case "inspect", "failures" -> cases(result, plan, views, digest);
            default -> throw new GatewayException(422, "UNKNOWN_DIAGNOSTIC_TOOL");
        };
    }

    private static ObjectNode summaries(ObjectNode result, JsonNode plan, ObjectNode report,
                                        Function<String, String> digest) {
        var protocol = StudyProtocol.requested(report);
        var items = result.putArray("runs");
        boolean compare = plan.has("left");
        int page = plan.path("page").asInt(1);
        int offset = (page - 1) * RUNS;
        int count = 0;
        var visited = new HashSet<String>();
        var members = new HashSet<String>();
        String selectedMember = null;
        for (var domain : report.required("domains")) {
            String name = identifier(domain, "domain");
            for (var document : domain.required("document_results")) {
                String current = Job.uuid(document, "member_id").toString();
                valid(members.add(current));
                for (var arm : document.required("arms")) {
                    String run = Job.field(arm, "run_id");
                    valid(run.matches("[0-9a-f]{32}") && visited.add(run));
                    String code = identifier(arm, "arm_code");
                    valid(protocol.supports(code));
                    if (compare) {
                        boolean left = run.equals(plan.path("left").asText());
                        if (!left && !run.equals(plan.path("right").asText())) {
                            continue;
                        }
                        require(code.equals(protocol.pair().get(left ? 0 : 1))
                                && (selectedMember == null || selectedMember.equals(current)), 422, "UNPAIRED_RUNS");
                        selectedMember = current;
                        for (var key : List.of("planned", "paired", "missing")) {
                            result.put(key, count(document, key));
                        }
                        var delta = document.path("delta");
                        valid(delta.isNull() || (delta.isNumber() && Math.abs(delta.doubleValue()) <= 1));
                        result.set("delta", delta);
                    } else if (count++ < offset || items.size() == RUNS) {
                        continue;
                    }
                    var item = object().put("run_id", run).put("artifact_digest", digest.apply(run))
                            .put("member_id", current).put("domain", name).put("arm_code", code);
                    for (var key : List.of("answerable", "judged", "correct", "unanswerable", "correct_refusals")) {
                        item.put(key, count(arm, key));
                    }
                    JsonNode rate = arm.path("pass_rate");
                    valid(rate.isNull() || (rate.isNumber() && rate.doubleValue() >= 0 && rate.doubleValue() <= 1));
                    item.set("pass_rate", rate);
                    if (compare && run.equals(plan.path("left").asText())) {
                        items.insert(0, item);
                    } else {
                        items.add(item);
                    }
                }
            }
        }
        if (compare) {
            require(items.size() == 2, 403, "DISCLOSURE_FORBIDDEN");
            result.put("scope", "DOCUMENT").put("interpretation",
                    "同一文档的登记主对照。差值为候选组减基线组，缺判时保留空值。不能据此推断跨文档效果。");
        } else {
            result.put("page", page).put("total_runs", count);
            if (count > offset + RUNS) {
                result.put("next_page", page + 1);
            }
        }
        return result;
    }

    private static ObjectNode cases(ObjectNode result, JsonNode plan, List<ObjectNode> views,
                                    Function<String, String> digest) {
        String run = Job.field(plan, "run_id");
        String artifact = digest.apply(run);
        valid(!views.isEmpty() && views.size() == plan.required("coordinates").size());
        var groups = result.putObject("groups");
        for (int i = 0; i < views.size(); i++) {
            var view = views.get(i);
            var coordinate = plan.required("coordinates").get(i);
            valid(run.equals(view.path("run_id").textValue())
                    && view.path("case_id").equals(coordinate.path("case_id"))
                    && view.path("repetition").equals(coordinate.path("repetition")));
            var finding = observation(view, artifact);
            String group = finding.required("category").textValue();
            groups.withArray(group).add(finding);
        }
        result.put("examined", views.size()).put("scope", "SELECTED_CASES")
                .put("limitation", "只按已披露的回答判定和阶段观测分组。原文坐标不能证明证据充分或错误原因。");
        for (String key : List.of("page", "next_page")) {
            if (plan.has(key)) {
                result.set(key, plan.get(key));
            }
        }
        return result;
    }

    private static ObjectNode observation(JsonNode view, String artifact) {
        var finding = object().put("verdict", identifier(view, "verdict"));
        var citation = finding.putObject("citation").put("run_id", Job.field(view, "run_id"))
                .put("artifact_digest", artifact).put("case_id", identifier(view, "case_id"))
                .put("repetition", count(view, "repetition")).put("stage", "answer");
        var stages = citation.putObject("retrieval");
        var gaps = finding.putArray("gaps");
        for (var raw : view.required("stages")) {
            String name = identifier(raw, "stage");
            String status = identifier(raw, "observation_status");
            String completeness = identifier(raw, "completeness");
            valid(STAGES.contains(name) && !stages.has(name) && STATUS.contains(status)
                    && COMPLETENESS.contains(completeness));
            var stage = stages.putObject(name).put("status", status).put("completeness", completeness);
            valid(raw.path("positions").isArray());
            if (!status.equals("observed")) {
                valid(raw.path("item_count").isNull() && raw.path("positions").isEmpty()
                        && completeness.equals("unknown"));
                gaps.add(name + "." + status);
                continue;
            }
            int n = count(raw, "item_count");
            stage.put("item_count", n);
            if (!completeness.equals("complete")) {
                gaps.add(name + "." + completeness);
            }
            valid(raw.path("positions").size() == Math.min(5, n));
            var ranks = new HashSet<Integer>();
            var evidence = stage.putArray("positions");
            for (var position : raw.required("positions")) {
                int rank = count(position, "rank");
                valid(rank > 0 && ranks.add(rank));
                if (completeness.equals("complete") || completeness.equals("truncated")) {
                    valid(rank == ranks.size());
                }
                ReportProjection.locations(position);
                if (!position.path("locations").isEmpty() && evidence.size() < EVIDENCE_LIMIT) {
                    var locations = evidence.addObject().put("rank", rank).putArray("locations");
                    for (var location : position.required("locations")) {
                        valid(!location.isEmpty());
                        if (locations.size() < EVIDENCE_LIMIT) {
                            locations.add(location);
                        }
                    }
                }
            }
            if (n > 0 && evidence.isEmpty()) {
                gaps.add(name + ".no_disclosed_coordinates");
            }
        }
        valid(stages.size() == STAGES.size());
        var context = stages.required("context");
        return switch (finding.path("verdict").asText()) {
            case "correct" -> explain(finding, "CORRECT", "回答判定正确，单独记录。");
            case "needs_review" -> explain(finding, "PENDING", "回答待复核，不能计为错误。");
            case "unavailable" -> explain(finding, "UNAVAILABLE", "缺少可用的回答判定。");
            case "incorrect" -> {
                if (!context.has("item_count")) {
                    yield explain(finding, "INCORRECT_CONTEXT_UNAVAILABLE", "回答判错，最终上下文没有可用观测。");
                }
                if (context.path("item_count").asInt() > 0) {
                    yield explain(finding, "INCORRECT_WITH_CONTEXT", "回答判错，最终上下文中有观测项。");
                }
                if (!context.path("completeness").asText().equals("complete")) {
                    yield explain(finding, "INCORRECT_CONTEXT_UNAVAILABLE", "回答判错，上下文观测不完整，无法确认是否为空。");
                }
                yield explain(finding, "INCORRECT_EMPTY_CONTEXT", "回答判错，完整观测显示最终上下文为空。");
            }
            default -> throw new GatewayException(409, "ARTIFACT_INVALID");
        };
    }

    private static ObjectNode explain(ObjectNode finding, String category, String explanation) {
        return finding.put("category", category).put("explanation", explanation);
    }

    private static String identifier(JsonNode item, String key) {
        String value = item.path(key).textValue();
        valid(value != null && value.matches("[A-Za-z0-9_-]{1,128}"));
        return value;
    }

    private static int count(JsonNode item, String key) {
        var number = item.path(key);
        valid(number.isInt() && number.intValue() >= 0);
        return number.intValue();
    }

    private static void valid(boolean condition) {
        require(condition, 409, "ARTIFACT_INVALID");
    }

    private static ObjectNode object() {
        return JsonNodeFactory.instance.objectNode();
    }
}
