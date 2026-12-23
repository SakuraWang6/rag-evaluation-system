"""Synthetic study reports and the one-time controller authorization boundary."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.managed import reports
from rag_eval.managed.coordination import Execution
from rag_eval.managed.reports import (
    Decision,
    FreezeRequest,
    _classification,
    _domains,
    _locations,
    _text,
)
from rag_eval.reviews import CaseReviewSource, CaseReviewVerdict
from tests.rag_eval_platform.managed_fixture import fixture, prepare_sealed_pair
from tests.rag_eval_platform.test_managed_execution import SECRET, Job, _headers, _reply

DIGEST = "sha256:" + "1" * 64
ROOT = "/internal/v1/reports/"
CALLBACK = "http://127.0.0.1:1/internal/v1/disclosures/authorize"


def _post(client, operation, data, **scope):
    payload = json.dumps(data).encode()
    return client.post(
        ROOT + operation,
        content=payload,
        headers=_headers(operation + "-report", payload, **scope),
    )


def _access(version, **coordinates):
    return {
        "study_id": version["study_id"],
        "registration_id": version["registration_id"],
        "report_digest": version["report_digest"],
        "subject_id": "researcher",
        "disclosure_id": str(uuid4()),
        "request_id": str(uuid4()),
        **coordinates,
    }


def _batch():
    return {
        "study_id": str(uuid4()),
        "registration_id": str(uuid4()),
        "registration_digest": DIGEST,
        "classification": "EXPLORATORY",
        "analysis": {
            "paired_comparison": "A:B",
            "primary_metric": "answer_pass_rate",
            "scoring_rubric": "restricted-grading-policy",
            "uncertainty": "synthetic",
            "correction": "Holm",
            "thresholds": {"minimum_gain": 0.1, "evidence_coverage": 0.9},
            "exclusions": [],
        },
        "runs": [],
    }


def _client(service):
    return TestClient(
        create_app(
            service, managed=True, hmac_secret=SECRET, control_url="http://127.0.0.1:1"
        )
    )


def test_read_requires_distinct_scope_and_successful_one_time_authorization(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    service = fixture(tmp_path)
    query = _access({**_batch(), "report_digest": DIGEST})
    payload = json.dumps(query).encode()
    received = []

    async def reject(_client, url, *, headers, content):
        assert url == CALLBACK and content == payload
        assert headers["Authorization"].startswith("Bearer ")
        received.append(content)
        if len(received) == 1:
            return httpx.Response(403, json={"secret": "private refusal"})
        if len(received) == 2:
            return httpx.Response(200, json={"unexpected": True})
        raise httpx.ReadTimeout("private timeout")

    monkeypatch.setattr(httpx.AsyncClient, "post", reject)
    with _client(service) as client:
        assert client.post(ROOT + "read", content=payload).status_code == 401
        for headers in (
            _headers("dispatch", payload, job=str(uuid4()), epoch=1),
            _headers("resolve", payload),
            _headers("freeze-report", payload),
            _headers("read-report", payload + b" "),
        ):
            assert (
                client.post(ROOT + "read", content=payload, headers=headers).status_code
                == 403
            )
        assert not received
        for status in (403, 403, 503):
            reply = _post(client, "read", query)
            assert reply.status_code == status
            assert "private" not in reply.text
        assert len(received) == 3
        assert not (tmp_path / "managed" / "reports").exists()


def test_frozen_versions_are_immutable_and_revalidate_the_whole_batch(
    tmp_path, monkeypatch
):
    platform = Path(__file__).parents[2]
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(map(str, [platform, platform / "src"]))
    )
    service = fixture(tmp_path)
    prepare_sealed_pair(service, tmp_path)
    batch = _batch()
    member = str(uuid4())
    grant = str(uuid4())
    published = Event()
    used = set()

    def callback(_self, purpose, **body):
        if purpose == "artifact":
            published.set()
        return _reply()

    async def authorize(_client, url, *, headers, content):
        assert url == CALLBACK
        nonce = json.loads(content)["request_id"]
        if nonce in used:
            return httpx.Response(403)
        used.add(nonce)
        return httpx.Response(200, json={})

    monkeypatch.setattr(Execution, "call", callback)
    monkeypatch.setattr(httpx.AsyncClient, "post", authorize)
    with _client(service) as client:
        for arm in "AB":
            published.clear()
            job = Job(service, client, name="sealed-" + arm, analysis=batch["analysis"])
            assert (
                job.dispatch(
                    registration_id=batch["registration_id"], grant_id=grant
                ).status_code
                == 202
            )
            assert published.wait(15)
            record = service.run_records.get(job.run_id)
            batch["runs"].append(
                {
                    "run_id": job.run_id,
                    "experiment_id": record.experiment_id,
                    "plan_digest": record.resolved_plan_digest,
                    "artifact_digest": record.artifact_digest,
                    "domain": "qasper",
                    "member_id": member,
                    "arm_code": arm,
                }
            )
        for changed in (
            {"runs": batch["runs"][:1]},
            {"registration_id": str(uuid4())},
            {"analysis": dict(batch["analysis"], scoring_rubric="revised")},
            {
                "runs": [
                    dict(batch["runs"][0], arm_code="B"),
                    dict(batch["runs"][1], arm_code="A"),
                ]
            },
            {
                "runs": [
                    batch["runs"][0],
                    dict(batch["runs"][1], artifact_digest=DIGEST),
                ]
            },
            {"verdict": "correct"},
        ):
            assert _post(client, "freeze", batch | changed).status_code == 409
        result = _post(client, "freeze", batch)
        assert result.status_code == 200
        old = result.json()
        assert set(old) == {
            "study_id",
            "registration_id",
            "report_digest",
            "classification",
        }
        assert (
            _post(
                client, "freeze", batch | {"runs": list(reversed(batch["runs"]))}
            ).json()
            == old
        )
        query = _access(old)
        summary = _post(client, "read", query)
        assert summary.status_code == 200
        assert summary.headers["cache-control"] == "no-store"
        assert "restricted-grading-policy" not in summary.text
        assert summary.json()["domains"][0]["documents"] == 1
        stages = summary.json()["domains"][0]["attribution"]
        assert stages["scope"] == "CONFIGURATION_ONLY"
        assert stages["upstream_differences"] == 1
        assert stages["stages"][0]["matched"] == stages["stages"][1]["different"] == 1
        assert _post(client, "read", query).status_code == 403
        run_id = batch["runs"][0]["run_id"]
        case = service.run_history.artifact_reader(run_id).cases()[0]
        coordinates = {
            "run_id": run_id,
            "case_id": case.case_id,
            "repetition": case.repetition,
        }
        assert (
            _post(
                client, "read", _access(old, **dict(coordinates, repetition=99))
            ).status_code
            == 409
        )
        row = _post(client, "read", _access(old, **coordinates))
        assert row.status_code == 200
        assert row.json()["question"] == case.question
        assert row.json()["evidence"][0]["locations"] == []
        assert row.json()["comparison"]["stages"][1]["first_difference"] == 2
        assert "rank-fixture-" not in row.text
        assert case.adapter_result.trace.answer.content not in row.text
        assert (
            not {"gold", "prompt", "trace", "review", "error", "reference_answer"}
            & row.json().keys()
        )
        verdict = (
            CaseReviewVerdict.INCORRECT
            if row.json()["verdict"] == "correct"
            else CaseReviewVerdict.CORRECT
        )
        service.case_reviews.append(
            **coordinates,
            artifact_case_digest=case.case_digest,
            verdict=verdict,
            source=CaseReviewSource.HUMAN,
            reviewer="restricted-actor",
            note="restricted-note",
        )
        latest = _post(client, "freeze", batch).json()
        assert latest["report_digest"] != old["report_digest"]
        revised = _post(client, "read", _access(latest, **coordinates))
        assert revised.json()["verdict"] == verdict.value
        assert "restricted-" not in revised.text
        assert _post(client, "read", _access(old, **coordinates)).json() == row.json()
        with monkeypatch.context() as change:
            change.setattr(reports, "_case_view", lambda *_: {"new": "extra content"})
            rejected = _post(client, "read", _access(old, **coordinates))
            assert rejected.status_code == 409 and "extra content" not in rejected.text
        path = (
            tmp_path
            / "managed"
            / "reports"
            / old["study_id"]
            / (old["report_digest"][7:] + ".json")
        )
        frozen = reports.Snapshot.model_validate_json(path.read_bytes())
        # Recreate the original immutable v1 encoding. A current reader must
        # still verify it, without exposing the newly approved v2 fields.
        historical = frozen.model_dump(mode="json", exclude={"projection"})
        historical["version"] = "managed-report/1"
        historical["domains_digest"] = reports.digest_json(
            reports._domains(frozen.batch, frozen.decisions)
        )
        historical["batch"].pop("metering_complete")
        for pin in historical["batch"]["runs"]:
            pin.pop("config_digest")
            pin.pop("query_tokens")
        for pin, item in zip(frozen.batch.runs, historical["decisions"], strict=True):
            source = service.run_history.artifact_reader(pin.run_id).cases()[0]
            item["view_digest"] = reports.digest_json(
                reports._case_view(pin, source, item["verdict"])
            )
            for key in (
                "observations",
                "comparison",
                "synthetic",
                "failed",
                "worker_identity_digest",
            ):
                item.pop(key)
        legacy = (
            json.dumps(historical, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        legacy_digest = hashlib.sha256(legacy).hexdigest()
        path.with_name(legacy_digest + ".json").write_bytes(legacy)
        prior = old | {"report_digest": "sha256:" + legacy_digest}
        legacy_summary = _post(client, "read", _access(prior))
        assert legacy_summary.status_code == 200
        assert "inference" not in legacy_summary.text
        legacy_case = _post(client, "read", _access(prior, **coordinates))
        assert legacy_case.status_code == 200
        assert "stages" not in legacy_case.text and "comparison" not in legacy_case.text
        # Even full scores and an optimistic controller cannot promote a fake worker.
        formal = frozen.batch.model_copy(update={"classification": "CONFIRMATORY"})
        judged = tuple(
            item.model_copy(update={"verdict": "correct", "evidence_observed": True})
            for item in frozen.decisions
        )
        verify = Mock(wraps=reports.strict_pair)
        monkeypatch.setattr(reports, "strict_pair", verify)
        assert (
            _classification(service, formal, judged, _domains(formal, judged))
            == "EXPLORATORY"
        )
        verify.assert_called_once_with(
            service, run_id, batch["runs"][1]["run_id"], analysis=batch["analysis"]
        )
        path.write_bytes(path.read_bytes() + b" ")
        assert _post(client, "read", _access(old)).status_code == 409
        # Corruption of B blocks even an otherwise approved A read.
        other = (
            tmp_path
            / "runs"
            / batch["runs"][1]["run_id"]
            / "artifact-v2"
            / "summary.json"
        )
        other.write_bytes(b"{}")
        assert _post(client, "read", _access(latest, **coordinates)).status_code == 409


def test_document_weighting_and_missing_pairs_cannot_inflate_a_rate(monkeypatch):
    batch = _batch()
    rows = []
    for doc, size in enumerate((1, 3)):
        member = str(uuid4())
        for code in "ABCD":
            run = uuid4().hex
            batch["runs"].append(
                {
                    "run_id": run,
                    "experiment_id": f"study-{doc}-{code}",
                    "plan_digest": DIGEST,
                    "artifact_digest": DIGEST,
                    "domain": "tatqa",
                    "member_id": member,
                    "arm_code": code,
                }
            )
            for question in range(size):
                for repetition in [1, 2]:
                    rows.append(
                        Decision(
                            run_id=run,
                            case_id=f"Q{question}",
                            repetition=repetition,
                            case_digest=DIGEST,
                            view_digest=DIGEST,
                            authorization_digest=DIGEST,
                            answerable=True,
                            evidence_observed=True,
                            verdict="correct"
                            if doc == 0 or code == "B"
                            else "incorrect",
                            correctness_digest=DIGEST,
                            support_digest=DIGEST,
                        )
                    )
    request = FreezeRequest.model_validate_json(json.dumps(batch))
    (summary,) = _domains(request, tuple(rows))
    assert [item["pass_rate"] for item in summary["arms"][:2]] == [0.5, 1.0]
    assert summary["delta"] == 0.5 and summary["wins"] == 6 and summary["ties"] == 2
    formal = request.model_copy(update={"classification": "CONFIRMATORY"})
    pair = Mock(return_value=True)
    reference = Mock(return_value=True)
    monkeypatch.setattr(reports, "strict_pair", pair)
    monkeypatch.setattr(reports, "strict_reference", reference)
    assert _classification(None, formal, rows, [summary]) == "CONFIRMATORY"
    assert pair.call_args_list == [
        call(
            None,
            formal.runs[i].run_id,
            formal.runs[i + 1].run_id,
            analysis=formal.analysis,
        )
        for i in (0, 4)
    ]
    assert reference.call_args_list == [
        call(None, pin.run_id, analysis=formal.analysis, arm_code=pin.arm_code)
        for pin in formal.runs
        if pin.arm_code in {"C", "D"}
    ]
    reference.return_value = False
    assert _classification(None, formal, rows, [summary]) == "EXPLORATORY"
    reference.return_value = True
    insufficient = [
        item.model_copy(update={"evidence_observed": False}) for item in rows
    ]
    assert _classification(None, formal, insufficient, [summary]) == "EXPLORATORY"
    rows[0] = rows[0].model_copy(update={"verdict": "needs_review"})
    (missing,) = _domains(request, tuple(rows))
    assert missing["paired"] == 7 and missing["missing"] == 1
    assert missing["delta"] is None and missing["arms"][0]["pass_rate"] is None
    assert _classification(None, formal, rows, [missing]) == "EXPLORATORY"


def test_snippets_never_export_untrusted_locator_metadata_and_mask_secrets():
    assert _text("provider API_KEY=private", 160, None) == "[redacted]"
    assert _text("answer prefixed hidden prompt", 160, "hidden prompt") == "[redacted]"
    assert len(_text("x" * 999, 160, None)) <= 160
    locator = SimpleNamespace(
        coordinates={"row": 2, "column": 3, "api_key": "secret", "body_ordinal": True},
        text_start=None,
    )
    edge = SimpleNamespace(
        edge_id="edge",
        native_chunk_id="chunk",
        canonical_locator=locator,
        native_content_sha256="content",
        source_sha256="source",
    )
    trace = SimpleNamespace(
        provenance_edges=[edge], source_identity=SimpleNamespace(source_sha256="source")
    )
    item = SimpleNamespace(
        native_chunk_id="chunk", provenance_edge_ids=["edge"], content_sha256="content"
    )
    assert _locations(trace, item) == [{"row_index": 2, "column_index": 3}]
    item.native_chunk_id = "different"
    assert not _locations(trace, item)


def test_registered_two_document_example_weights_documents_and_not_repetitions():
    request = _batch()
    rows = []
    controls = {}
    for document, questions, scores in (("X", 2, (2, 3)), ("Y", 8, (12, 12))):
        member = uuid4()
        controls[member] = True
        for code, passed in zip("ABCD", (*scores, 0, 1), strict=True):
            run = uuid4().hex
            request["runs"].append(
                {
                    "run_id": run,
                    "member_id": str(member),
                    "arm_code": code,
                    "experiment_id": f"{document}-{code}",
                    "domain": "qasper",
                    "plan_digest": DIGEST,
                    "artifact_digest": DIGEST,
                    "query_tokens": 3 * questions * 2,
                }
            )
            for i in range(questions * 2):
                rows.append(
                    Decision(
                        run_id=run,
                        case_id=f"q{i // 2}",
                        repetition=1 + i % 2,
                        case_digest=DIGEST,
                        view_digest=DIGEST,
                        authorization_digest=DIGEST,
                        answerable=True,
                        evidence_observed=True,
                        verdict="correct" if i < passed else "incorrect",
                        correctness_digest=DIGEST,
                        support_digest=DIGEST,
                    )
                )
    request["metering_complete"] = True
    batch = FreezeRequest.model_validate_json(json.dumps(request))
    (summary,), comparisons = reports._results(batch, rows, controls)
    assert [arm["pass_rate"] for arm in summary["arms"][:2]] == [0.625, 0.75]
    assert summary["delta"] == 0.125
    assert summary["questions"] == 10 and summary["paired"] == summary["planned"] == 20
    assert len(comparisons) == 40
    assert sorted(d["delta"] for d in summary["document_results"]) == [0.0, 0.25]
    assert summary["arms"][0]["tokens_per_query"] == 3
    assert summary["arms"][0]["query_tokens"] == 60
    with_reference = request["runs"]
    request["runs"] = [
        item for item in with_reference if item["arm_code"] in ("A", "B")
    ]
    selected = {item["run_id"] for item in request["runs"]}
    (pair,), _ = reports._results(
        FreezeRequest.model_validate_json(json.dumps(request)),
        [row for row in rows if row.run_id in selected],
        controls,
    )
    for field in (
        "delta",
        "questions",
        "planned",
        "paired",
        "wins",
        "losses",
        "ties",
        "attribution",
    ):
        assert pair[field] == summary[field]
