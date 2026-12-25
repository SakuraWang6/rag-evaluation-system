"""Synthetic cases for StudyCapacityIT. Java owns real admission, grants and delivery."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn

from rag_eval.managed import reports
from rag_eval.managed.api import create_managed_app
from tests.rag_eval_platform.managed_fixture import fixture


def decision(_service, pin, case, dispatch, _receipt):
    # B wins once per fourteen documents. Every question has a verdict,
    # but no actual model trace or support assessment exists.
    ordinal = int(pin.experiment_id.split("-")[1])
    win = pin.arm_code == "B" and (ordinal - 1) % 14 == 0
    verdict = "correct" if win else "incorrect"
    return reports.Decision(
        run_id=pin.run_id,
        case_id=case.case_id,
        repetition=case.repetition,
        case_digest=case.case_digest,
        view_digest=reports.digest_json(reports._observed_view(pin, case, verdict)),
        authorization_digest=dispatch.authorization,
        answerable=True,
        evidence_result="no_trace",
        support_unavailable_reason="context_unobserved",
        synthetic=True,
        verdict=verdict,
        correctness_digest=reports.digest_json(verdict),
        support_digest=reports.digest_json(None),
        observations=reports.attribution.observe(case, None),
    )


def serve(home: Path, port: int, questions: int):
    service = fixture(home, managed_secret=os.environ["RAG_EVAL_SERVICE_SECRET"])
    app = create_managed_app(service)

    def synthetic_cases(_, batch):
        assert batch.analysis["inference"]["data_kind"] == "SYNTHETIC"
        for pin in batch.runs:
            dispatch = SimpleNamespace(authorization=pin.plan_digest)
            for i in range(1, questions + 1):
                case = SimpleNamespace(
                    case_id=f"question{i}",
                    repetition=1,
                    seed=17,
                    question="Mock research question",
                    adapter_result=None,
                    evaluation=SimpleNamespace(pipeline_deltas=()),
                    case_digest=reports.digest_json(
                        [pin.artifact_digest, pin.run_id, i]
                    ),
                )
                yield pin, case, dispatch, None

    with (
        patch.object(reports, "_verified_cases", synthetic_cases),
        patch.object(reports, "_decision", decision),
        patch.object(reports, "strict_pair", lambda *_a, **_kw: False),
    ):
        uvicorn.run(app, host="127.0.0.1", port=port, access_log=False)


if __name__ == "__main__":
    serve(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]))
