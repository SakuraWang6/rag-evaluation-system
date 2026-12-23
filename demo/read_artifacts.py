"""Read only the two bundled demo runs inside the disposable Compose CLI."""

import json
import re
from collections import Counter
from pathlib import Path

from driver import HOME, OWNER, REVISION, SUITES, client
from rag_eval.managed.admission import Dispatch, resolve
from rag_eval.managed.attribution import stages
from rag_eval.managed.receipts import publication
from rag_eval.managed.reports import _locations
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths


def inspect(service, control, run_id):
    if not re.fullmatch("[0-9a-f]{32}", run_id):
        raise ValueError("unexpected run identifier")
    progress = control.get(f"runs/{run_id}/progress").raise_for_status().json()
    if (
        progress["visibility"],
        progress["status"],
        progress["completed"],
        progress["total"],
    ) != ("DEV", "COMPLETED", 5, 5):
        raise ValueError("expected a complete development run")
    dispatch = Dispatch.model_validate_json(
        (HOME / "managed" / run_id / "dispatch.json").read_bytes()
    )
    binding = dispatch.expected["suite_binding"]
    suite = binding["suite_key"]
    if (
        dispatch.grant_id is not None
        or dispatch.expected["split"] != "dev"
        or binding["owner_id"] != OWNER
        or binding["revision"] != REVISION
        or suite not in SUITES
        or binding["manifest_digest"] != SUITES[suite]
    ):
        raise ValueError("expected a bundled synthetic suite")
    resolve(service, dispatch.experiment_id).validate(dispatch)
    record = service.run_history.get(run_id)
    if record.resolved_plan_digest != dispatch.plan_digest:
        raise ValueError("plan mismatch")
    proof = publication(service.run_history, record)
    cases = service.run_history.artifact_case_models(run_id)
    if len(cases) != 5:
        raise ValueError("unexpected case count")
    case = min(cases, key=lambda c: c.case_id)
    trace = case.adapter_result.trace
    # Only numeric DOCX positions, no text, native identifiers or Gold.
    sample = {}
    for name, stage in stages(trace).items():
        if stage.observation_status.value != "observed" or not stage.items:
            raise ValueError("missing demo observations")
        item = stage.items[0]
        sample[name] = {
            "items": len(stage.items),
            "rank": item.native_rank,
            "locations": _locations(trace, item),
        }
    return {
        "artifact_digest": proof["artifact_digest"],
        "suite": suite,
        "manifest_digest": SUITES[suite],
        "progress": {
            k: progress[k] for k in ("visibility", "status", "completed", "total")
        },
        "answers": dict(
            Counter(
                c.answer_judgment.value or c.answer_judgment.status.value for c in cases
            )
        ),
        "retrieval": {
            m["metric_id"]: {"value": m["value"], "observed": m["observed_count"]}
            for m in proof["metrics"]
            if m["metric_id"]
            in {"ranked_complete_evidence_mrr@5", "candidate_evidence_coverage@20"}
            and m["status"] == "observed"
            and m["total_count"] == 5
        },
        "example": {
            "case_id": case.case_id,
            "repetition": case.repetition,
            "stages": sample,
        },
    }


def main():
    service = PlatformService(
        PlatformPaths(HOME), managed_secret=Path("/run/worker/handoff").read_text()
    )
    with client() as control:
        listing = control.get("jobs").raise_for_status().json()
        if len(listing["items"]) != 2 or listing["next_cursor"]:
            raise ValueError("use a clean demo project with exactly two jobs")
        result = {
            j["run_id"]: inspect(service, control, j["run_id"])
            for j in listing["items"]
        }
        if {r["suite"] for r in result.values()} != set(SUITES):
            raise ValueError("missing demo suite")
        print(json.dumps(result))


if __name__ == "__main__":
    main()
