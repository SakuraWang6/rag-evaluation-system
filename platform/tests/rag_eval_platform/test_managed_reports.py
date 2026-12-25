"""Synthetic study reports and the one-time controller authorization boundary."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from rag_eval.api import create_app
from rag_eval.contracts.observation import (
    ObservationCompleteness,
    ObservationStatus,
    StageName,
)
from rag_eval.managed import reports
from rag_eval.managed.coordination import Execution
from rag_eval.managed.reports import (
    Decision,
    FreezeRequest,
    _classification,
    _decision,
    _domains,
    _locations,
    _text,
)
from rag_eval.reviews import AnswerSupportVerdict, CaseReviewSource, CaseReviewVerdict
from rag_eval.runs.orchestration import EvaluationEngine
from tests.rag_eval_platform.managed_fixture import fixture, prepare_sealed_pair
from tests.rag_eval_platform.test_managed_execution import SECRET, Job, _headers, _reply
from tests.rag_eval_platform.test_managed_inference import (
    guarded_parameters,
    parameters,
    study_analysis,
)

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


def _batch(domain="qasper"):
    return {
        "study_id": str(uuid4()),
        "registration_id": str(uuid4()),
        "registration_digest": DIGEST,
        "classification": "EXPLORATORY",
        "analysis": study_analysis((domain,)),
        "runs": [],
    }


def _client(service):
    return TestClient(
        create_app(
            service, managed=True, hmac_secret=SECRET, control_url="http://127.0.0.1:1"
        )
    )


def test_freeze_rejects_an_oversized_body_before_parsing_or_storage(
    tmp_path, monkeypatch
):
    from rag_eval.managed import api

    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    service = fixture(tmp_path)
    monkeypatch.setattr(api, "MAX_FREEZE_BYTES", 8)
    with _client(service) as client:
        response = _post(client, "freeze", {"runs": []})
        assert response.status_code == 413
        assert "REPORT_CAPACITY_EXCEEDED" in response.text
        assert not (tmp_path / "managed" / "reports").exists()


def test_freeze_capacity_applies_to_new_batches_only(monkeypatch):
    batch, _ = _paired_study("AB", size=8)
    body = batch.model_dump_json()
    monkeypatch.setattr(reports, "MAX_DOCUMENTS", 16)
    assert FreezeRequest.model_validate_json(body) == batch
    monkeypatch.setattr(reports, "MAX_DOCUMENTS", 15)
    with pytest.raises(ValueError, match="capacity"):
        FreezeRequest.model_validate_json(body)
    assert reports._ArchivedBatch.model_validate_json(body).runs == batch.runs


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
    prepare_sealed_pair(service, tmp_path, hide_secondary_context=True)
    references = json.loads((tmp_path / "sealed-plans.json").read_bytes())["plans"]
    experiments = {item["arm_code"]: item["experiment_id"] for item in references}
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
            job = Job(
                service, client, name=experiments[arm], analysis=batch["analysis"]
            )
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
            {
                "analysis": {
                    k: v for k, v in batch["analysis"].items() if k != "protocol"
                }
            },
            {
                "analysis": {
                    k: v for k, v in batch["analysis"].items() if k != "inference"
                }
            },
            {
                "analysis": dict(
                    batch["analysis"],
                    inference=parameters(("qasper",), data_kind="SYNTHETIC"),
                )
            },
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
        assert "scoring_rubric" not in summary.text
        assert summary.json()["inference"]["method"] == "document-bootstrap/2"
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
        # A has visible context. The same old decision against B's answer-only
        # record stays in the ledger but never becomes an effective verdict.
        for pin in batch["runs"]:
            item = service.run_history.artifact_reader(pin["run_id"]).cases()[0]
            service.answer_support_reviews.append(
                run_id=pin["run_id"],
                case_id=item.case_id,
                repetition=item.repetition,
                artifact_case_digest=item.case_digest,
                verdict=AnswerSupportVerdict.SUPPORTED,
                source=CaseReviewSource.HUMAN,
                reviewer="restricted-actor",
                note="restricted-note",
            )
        latest = _post(client, "freeze", batch).json()
        assert latest["report_digest"] != old["report_digest"]
        revised = _post(client, "read", _access(latest, **coordinates))
        assert revised.json()["verdict"] == verdict.value
        assert revised.json()["version"] == "managed-report/4"
        assert row.json()["answer_support"]["revision"] == 0
        assert revised.json()["answer_support"] == {
            "revision": 1, "verdict": "supported", "source": "human", "unavailable_reason": None
        }
        secondary = coordinates | {"run_id": batch["runs"][1]["run_id"]}
        other = _post(client, "read", _access(latest, **secondary)).json()
        assert other["evidence_result"] == "no_trace"
        assert other["answer_support"] == {
            "revision": 0, "verdict": None, "source": None, "unavailable_reason": "context_unobserved"
        }
        report = _post(client, "read", _access(latest)).json()
        first, second = report["domains"][0]["arms"]
        assert first["answer_support"]["counts"]["supported"] == 1
        assert first["answer_support"]["coverage"]["supported_rate"] == 1
        assert second["answer_support"]["counts"]["supported"] == 0
        assert second["answer_support"]["coverage"] == {
            "eligible": 0, "judged": 0, "supported_rate": None,
            "unavailable_reasons": {"context_unobserved": 1},
        }
        assert "restricted-" not in json.dumps([other, report])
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
        _verify_archived_inference(service, frozen, tmp_path / "archive", monkeypatch)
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
            item.pop("support_unavailable_reason", None)
            item.pop("support_source", None)
            item["evidence_observed"] = item.pop("evidence_result") in {
                "complete",
                "partial",
                "missing",
            }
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
            item.model_copy(
                update={"verdict": "correct", "evidence_result": "complete"}
            )
            for item in frozen.decisions
        )
        verify = Mock(wraps=reports.strict_pair)
        monkeypatch.setattr(reports, "strict_pair", verify)
        assert (
            _classification(service, formal, judged, _domains(formal, judged))
            == "EXPLORATORY"
        )
        verify.assert_called_once_with(
            service,
            run_id,
            batch["runs"][1]["run_id"],
            analysis=batch["analysis"],
            checks=None,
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


def _verify_archived_inference(service, frozen, home, monkeypatch):
    """An old dispatch, analysis and projection must remain mutually verifiable."""
    archive = SimpleNamespace(
        paths=SimpleNamespace(home=home),
        home_access=service.home_access,
        run_records=service.run_records,
        run_history=service.run_history,
    )
    record = frozen.model_dump(mode="json")
    record["version"] = "managed-report/2"
    for item in record["decisions"]:
        item.pop("support_unavailable_reason", None)
        item.pop("support_source", None)
        item["evidence_observed"] = item.pop("evidence_result") in {
            "complete",
            "partial",
            "missing",
        }
    for domain in record["projection"]["domains"]:
        domain.pop("primary_documents")
        domain.pop("refusal_only_documents")
        rule = domain["inference"]
        rule["evidence_coverage"] = rule.pop("minimum_evidence_observation_rate")
        for arm in domain["arms"]:
            arm.pop("answer_support")
            rate = arm["evidence_observation_rate"]
            for key in list(arm):
                if key.startswith("evidence_") and key != "evidence_observed":
                    arm.pop(key)
            arm["evidence_coverage"] = rate
    analysis = record["batch"]["analysis"]
    analysis.pop("protocol")
    old = parameters(("qasper",), data_kind="SYNTHETIC")
    for rule in old["domains"].values():
        rule["evidence_coverage"] = rule.pop("minimum_evidence_observation_rate")
    analysis["inference"] = old
    for run, item in zip(frozen.batch.runs, record["decisions"], strict=True):
        path = Path("managed") / run.run_id / "dispatch.json"
        dispatch = reports.Dispatch.model_validate_json(
            (service.paths.home / path).read_bytes()
        )
        dispatch.execution_policy.model_extra["analysis"] = analysis
        item["authorization_digest"] = dispatch.authorization
        (home / path).parent.mkdir(parents=True)
        (home / path).write_text(dispatch.model_dump_json())
    projection = record["projection"]
    projection["inference"].update(
        method=old["version"],
        primary_test=old["primary_test"],
        interval="bonferroni_basic",
    )
    record["domains_digest"] = reports.digest_json(projection)
    raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    path = reports._path(archive, frozen.batch.study_id, digest)
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    query = reports.ReadRequest.model_validate_json(
        json.dumps(_access(record["batch"] | {"report_digest": digest}))
    )
    with monkeypatch.context() as check:
        for name in ("infer", "_decision", "_results", "_freeze_projection"):
            check.setattr(
                reports, name, Mock(side_effect=AssertionError("reevaluated"))
            )
        result = reports.read_report(archive, query)
        assert result["inference"] == projection["inference"]
        assert result["domains"] == projection["domains"]
        assert path.read_bytes() == raw
        with pytest.raises(ValueError):
            reports.freeze_report(
                archive, reports.Snapshot.model_validate_json(raw).batch
            )
        current = FreezeRequest.model_validate_json(frozen.batch.model_dump_json())
        copied = current.model_copy(
            update={"analysis": current.analysis | {"inference": old}}
        )
        with pytest.raises(ValueError, match="minimum_evidence_observation_rate"):
            reports.freeze_report(archive, copied)
        copied.analysis["inference"] = parameters(("qasper",), data_kind="SYNTHETIC")
        with pytest.raises(ValueError, match="document-bootstrap/2"):
            reports.freeze_report(archive, copied)


def test_document_weighting_and_missing_pairs_cannot_inflate_a_rate(monkeypatch):
    batch = _batch("tatqa")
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
                            evidence_result="complete",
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
            checks=None,
        )
        for i in (0, 4)
    ]
    assert reference.call_args_list == [
        call(
            None,
            pin.run_id,
            analysis=formal.analysis,
            arm_code=pin.arm_code,
            checks=None,
        )
        for pin in formal.runs
        if pin.arm_code in {"C", "D"}
    ]
    reference.return_value = False
    assert _classification(None, formal, rows, [summary]) == "EXPLORATORY"
    reference.return_value = True
    insufficient = [
        item.model_copy(update={"evidence_result": "no_trace"}) for item in rows
    ]
    # Missing evidence or an answer affects that domain, not execution identity.
    assert _classification(None, formal, insufficient, [summary]) == "CONFIRMATORY"
    rows[0] = rows[0].model_copy(update={"verdict": "needs_review"})
    (missing,) = _domains(request, tuple(rows))
    assert missing["paired"] == 7 and missing["missing"] == 1
    assert missing["delta"] is None and missing["arms"][0]["pass_rate"] is None
    assert _classification(None, formal, rows, [missing]) == "CONFIRMATORY"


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
                        evidence_result="complete",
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


def _paired_study(arms="ABCD", *, counts=None, plan=None, size=8):
    """Model the registered matrix with synthetic verdicts and no actual documents."""
    pins, rows = [], []
    for i in range(2 * size):
        questions, repeats, a, b = counts(i) if counts else (5, 1, 0, 2 + i % 2)
        for code in arms:
            run_id = f"{i * 4 + 'ABCD'.index(code) + 1:032x}"
            pins.append(
                reports.RunPin(
                    run_id=run_id,
                    experiment_id=run_id,
                    domain="qasper" if i < size else "tatqa",
                    member_id=UUID(int=i + 1),
                    arm_code=code,
                    plan_digest=DIGEST,
                    artifact_digest=DIGEST,
                    query_tokens=10,
                )
            )
            passed = {"A": a, "B": b}.get(code, 0)
            for j in range(questions * repeats):
                rows.append(
                    Decision(
                        run_id=run_id,
                        case_id=str(j // repeats),
                        repetition=1 + j % repeats,
                        case_digest=DIGEST,
                        view_digest=DIGEST,
                        authorization_digest=DIGEST,
                        answerable=True,
                        evidence_result="complete" if code != "D" else "no_trace",
                        support_unavailable_reason="context_unobserved" if code == "D" else None,
                        verdict="correct" if j < passed else "incorrect",
                        correctness_digest=DIGEST,
                        support_digest=DIGEST,
                    )
                )
    batch = FreezeRequest(
        study_id=UUID(int=1),
        registration_id=UUID(int=2),
        registration_digest=DIGEST,
        classification="CONFIRMATORY",
        metering_complete=True,
        runs=tuple(pins),
        analysis=study_analysis(data_kind="PUBLIC_HOLDOUT")
        | {"inference": plan or guarded_parameters()},
    )
    return batch, rows


@pytest.fixture
def freeze_pair(tmp_path, monkeypatch):
    """Isolate artifacts and worker identities, exercise freeze, storage and read."""
    service = SimpleNamespace(paths=SimpleNamespace(home=tmp_path), home_access=Mock())
    dispatch = SimpleNamespace(authorization=DIGEST)
    monkeypatch.setattr(reports, "strict_pair", Mock(return_value=True))
    monkeypatch.setattr(reports, "strict_reference", Mock(return_value=True))
    monkeypatch.setattr(reports, "_decision", lambda _, pin, row, *_args: row)
    monkeypatch.setattr(reports.attribution, "observe", lambda row, _: row.observations)

    def freeze(batch, rows):
        pins = {pin.run_id: pin for pin in batch.runs}
        monkeypatch.setattr(
            reports,
            "_verified_cases",
            lambda *_: ((pins[row.run_id], row, dispatch, None) for row in rows),
        )
        version = reports.freeze_report(service, batch)
        query = reports.ReadRequest.model_validate_json(json.dumps(_access(version)))
        with monkeypatch.context() as check:
            check.setattr(reports, "infer", Mock(side_effect=AssertionError("rerun")))
            return reports.read_report(service, query)

    return freeze


@pytest.mark.parametrize("size", [8, 9, 64])
def test_refusal_only_documents_are_outside_the_planned_endpoint(freeze_pair, size):
    batch, rows = _paired_study("AB", size=size)
    for i in range(10):
        rows[i] = rows[i].model_copy(update={"answerable": False, "verdict": "correct"})
    result = freeze_pair(batch, rows)
    assert result["version"] == "managed-report/4"
    first, second = result["domains"]
    assert first["documents"] == second["primary_documents"] == size
    assert first["primary_documents"] == size - 1
    assert first["refusal_only_documents"] == 1
    assert first["paired"] == first["planned"] == (size - 1) * 5
    assert first["missing"] == first["document_results"][0]["planned"] == 0
    assert first["document_results"][0]["delta"] is None
    for arm in first["arms"]:
        assert arm["unanswerable"] == arm["correct_refusals"] == 5
        assert arm["evidence_observed"] == arm["answerable"] == first["planned"]
    estimate = first["inference"]
    assert estimate["complete_documents"] == size - 1
    if size == 8:
        assert estimate["reasons"] == ["INSUFFICIENT_DOCUMENTS"]
    else:
        assert estimate["status"] == "ESTIMATED"
        assert not estimate["reasons"]


def test_inapplicable_domain_has_no_primary_denominator(freeze_pair):
    batch, rows = _paired_study("AB")
    rows = [row.model_copy(update={"answerable": False}) for row in rows]
    for domain in freeze_pair(batch, rows)["domains"]:
        assert domain["refusal_only_documents"] == 8
        assert (
            domain["primary_documents"] == domain["missing"] == domain["planned"] == 0
        )
        assert domain["delta"] is None
        assert domain["inference"]["reasons"] == [
            "NO_APPLICABLE_DOCUMENTS",
            "INSUFFICIENT_DOCUMENTS",
        ]
        for arm in domain["arms"]:
            assert arm["pass_rate"] is None
            assert (
                arm["evidence_observation_rate"]
                is arm["evidence_complete_rate"]
                is None
            )


def test_mixed_questions_and_real_missing_verdict_remain_in_their_denominators(
    freeze_pair,
):
    batch, rows = _paired_study("AB", size=9, counts=lambda _: (3, 2, 0, 3))
    for i, row in enumerate(rows):
        if row.case_id == "0":
            rows[i] = row.model_copy(update={"answerable": False})
    rows[2] = rows[2].model_copy(update={"verdict": "unavailable"})
    domain = freeze_pair(batch, rows)["domains"][0]
    assert domain["primary_documents"] == 9
    assert domain["planned"] == 36 and domain["paired"] == 35
    assert domain["missing"] == 1
    assert domain["delta"] is None
    assert domain["inference"]["complete_documents"] == 8
    assert domain["inference"]["reasons"] == ["INCOMPLETE_PAIRS"]
    assert domain["arms"][0]["unanswerable"] == 18
    with pytest.raises(ValueError, match="unpaired"):
        freeze_pair(batch, rows[1:])


def _observed_decision(
    monkeypatch,
    pin,
    row,
    context,
    *,
    status="completed",
    completeness=ObservationCompleteness.COMPLETE,
    review=None,
    execution="verified",
):
    def ledger(run, case, rep, *, human=None, **_):
        return SimpleNamespace(
            run_id=run,
            case_id=case,
            repetition=rep,
            decisions=[],
            latest_human=human,
            latest=None,
        )

    service = SimpleNamespace(
        case_reviews=SimpleNamespace(
            get=lambda *a, **kw: ledger(*a, **kw, human=review)
        ),
        answer_support_reviews=SimpleNamespace(get=ledger),
    )
    dispatch = SimpleNamespace(authorization=DIGEST, expected={})
    trace = SimpleNamespace(
        answer=SimpleNamespace(
            observation_status=ObservationStatus.OBSERVED, completeness=completeness, content="25%"
        ),
        final_context=SimpleNamespace(
            observation_status=ObservationStatus.OBSERVED,
            completeness=ObservationCompleteness.COMPLETE,
            items=(SimpleNamespace(content="synthetic context"),),
        ),
    )
    evaluation = SimpleNamespace(localizations=[] if context is None else [context])
    case = SimpleNamespace(
        case_id=row.case_id,
        repetition=row.repetition,
        case_digest=DIGEST,
        status=status,
        answer_judgment=SimpleNamespace(value=row.verdict, status=(
            "observed" if row.verdict in {"correct", "incorrect"} else row.verdict
        )),
        evidence_judgment=EvaluationEngine._evidence_judgment(evaluation),
        gold_answer=SimpleNamespace(kind="abstain" if review else "text"),
        adapter_result=SimpleNamespace(
            trace=trace, adapter_id="lightrag",
            telemetry={"query_execution": execution} if execution else {},
        ),
    )
    with monkeypatch.context() as artifacts:
        artifacts.setattr(reports, "artifact_digest", lambda _: DIGEST)
        artifacts.setattr(reports, "_observed_view", lambda *_: {})
        artifacts.setattr(reports.attribution, "observe", lambda *_: None)
        return _decision(service, pin, case, dispatch, None)


@pytest.mark.parametrize("execution", ["verified", "conflict", "unverified", None])
def test_native_controls_gate_pairing_independently_of_evidence_observation(
    freeze_pair, monkeypatch, execution
):
    batch, rows = _paired_study("AB")
    row = rows[5]
    rows[5] = _observed_decision(
        monkeypatch, batch.runs[1], row, None, execution=execution
    )
    result = freeze_pair(batch, rows)
    first, second = result["domains"]
    rule = first["inference"]
    assert first["planned"] == 40
    assert first["arms"][1]["evidence_observation_rate"] == 39 / 40
    if execution == "verified":
        assert not rows[5].failed and rows[5].verdict == "correct"
        assert rows[5].evidence_result == "unlocalized"
        assert first["paired"] == 40 and not first["missing"]
        assert result["comparison_eligible"]
        assert result["classification"] == "CONFIRMATORY"
        assert rule["status"] == "ESTIMATED"
    else:
        code = f"QUERY_EXECUTION_{(execution or 'unverified').upper()}"
        assert rows[5].failed and rows[5].verdict == "unavailable"
        assert rows[5].evidence_result == "execution_failed"
        assert first["paired"] == 39 and first["missing"] == 1
        assert first["delta"] is None
        assert not result["comparison_eligible"]
        assert result["classification"] == "EXPLORATORY"
        assert rule["status"] == second["inference"]["status"] == "DESCRIPTIVE"
        assert code in rule["reasons"] and code not in second["inference"]["reasons"]
        controls = dict.fromkeys((pin.member_id for pin in batch.runs), True)
        assert _classification(
            None, batch, rows, result["domains"], controls=controls
        ) == "EXPLORATORY"


@pytest.mark.parametrize(
    ("coverage", "expected", "complete"),
    [
        (0, "missing", 0),
        (0.5, "partial", 0),
        (1, "complete", 1),
        (None, "unavailable", None),
    ],
)
def test_evidence_observability_does_not_predict_a_hit(
    freeze_pair, monkeypatch, coverage, expected, complete
):
    batch, rows = _paired_study("AB", size=64)
    context = (
        None
        if coverage is None
        else SimpleNamespace(
            stage=StageName.CONTEXT,
            coverage_lower=coverage,
            coverage_upper=coverage,
            complete_recall_lower=int(coverage == 1),
            complete_recall_upper=int(coverage == 1),
        )
    )
    decision = _observed_decision(monkeypatch, batch.runs[0], rows[0], context)
    updated = [
        row.model_copy(update={"evidence_result": decision.evidence_result})
        for row in rows
    ]
    result = freeze_pair(batch, updated)
    assert result["inference"]["effect"] == (
        "BOTH_DOMAINS_IMPROVED" if coverage is not None else "NOT_ESTABLISHED"
    )
    for domain in result["domains"]:
        for arm in domain["arms"]:
            assert "evidence_coverage" not in arm
            assert arm["evidence_observation_rate"] == int(coverage is not None)
            assert arm["evidence_complete_rate"] == complete
            assert arm["evidence_" + expected] == 320
            assert arm["evidence_unavailable_reasons"] == (
                {"unlocalized": 320} if coverage is None else {}
            )


@pytest.mark.parametrize(
    ("status", "completeness"),
    [
        ("failed", ObservationCompleteness.COMPLETE),
        ("completed", ObservationCompleteness.TRUNCATED),
    ],
)
def test_unavailable_output_cannot_become_a_correct_refusal(
    monkeypatch, status, completeness
):
    batch, rows = _paired_study("AB")
    review = SimpleNamespace(revision=1, verdict=SimpleNamespace(value="correct"))
    decision = _observed_decision(
        monkeypatch,
        batch.runs[0],
        rows[0],
        None,
        status=status,
        completeness=completeness,
        review=review,
    )
    assert not decision.answerable and decision.verdict == "unavailable"


def test_frozen_document_gains_are_exact_across_baselines_and_denominators(freeze_pair):
    uniform = freeze_pair(*_paired_study("AB", counts=lambda _: (10, 1, 0, 1)))
    mixed = freeze_pair(
        *_paired_study("AB", counts=lambda i: (10, 1, 2, 3) if i % 2 else (10, 1, 0, 1))
    )
    assert uniform["inference"] == mixed["inference"]
    for left, right in zip(uniform["domains"], mixed["domains"], strict=True):
        assert left["delta"] == right["delta"] == 0.1
        assert left["inference"] == right["inference"]
        assert left["inference"]["reasons"] == ["DEGENERATE_RESAMPLING"]
    for sign in (1, 0, -1):

        def counts(i, sign=sign):
            # All documents have the same signed effect, with different baseline
            # rates, question counts and repetitions per question.
            q, r = (10, 1) if i % 2 == 0 else (15, 2)
            a = (2 + i % 5) * q * r // 10
            return q, r, a, a + sign * q * r // 10

        frozen = freeze_pair(*_paired_study(counts=counts))
        assert frozen["classification"] == "CONFIRMATORY"
        assert frozen["inference"]["effect"] == "NOT_ESTABLISHED"
        for domain in frozen["domains"]:
            assert {doc["delta"] for doc in domain["document_results"]} == {sign / 10}
            assert domain["delta"] == sign / 10
            test = domain["inference"]
            assert test["reasons"] == ["DEGENERATE_RESAMPLING"]
            assert test["status"] == "DESCRIPTIVE"
            assert test["lower"] is test["upper"] is None
            assert test["p_value"] is test["adjusted_p_value"] is None


def test_per_question_repetition_weights_survive_exact_aggregation(freeze_pair):
    batch, rows = _paired_study("AB", counts=lambda _: (2, 3, 0, 3))
    # First question +1 on one repetition, second question 0 on three.
    rows = [row for row in rows if row.case_id == "1" or row.repetition == 1]
    for domain in freeze_pair(batch, rows)["domains"]:
        assert domain["delta"] == 0.5
        assert domain["wins"] == 8 and domain["ties"] == 24


@pytest.mark.parametrize("plan", [guarded_parameters(), guarded_parameters(seed=29)])
def test_references_never_change_the_frozen_primary_family(freeze_pair, plan):
    baseline = freeze_pair(*_paired_study("AB", plan=plan))
    for arms, verdict in (
        ("ABC", "incorrect"),
        ("ABCD", "incorrect"),
        ("ABC", "unavailable"),
        ("ABCD", "needs_review"),
    ):
        batch, rows = _paired_study(arms, plan=plan)
        index = 5 * (len(arms) - 1)
        rows[index] = rows[index].model_copy(update={"verdict": verdict})
        frozen = freeze_pair(batch, rows)
        assert frozen["classification"] == "CONFIRMATORY"
        assert frozen["inference"] == baseline["inference"]
        assert frozen["inference"]["family_size"] == 2
        for expected, actual in zip(
            baseline["domains"], frozen["domains"], strict=True
        ):
            assert actual["paired"] == expected["paired"] == 40
            assert actual["delta"] == expected["delta"] == 0.5
            assert actual["inference"] == expected["inference"]
            assert actual["inference"]["status"] == "ESTIMATED"
        if verdict != "incorrect":
            reference = frozen["domains"][0]["arms"][-1]
            assert reference[verdict] == 1
            assert reference["pass_rate"] is None


def test_local_missingness_keeps_the_other_domain_and_its_holm_position(freeze_pair):
    batch, rows = _paired_study(plan=guarded_parameters(), size=64)
    full = freeze_pair(batch, rows)
    assert full["inference"]["effect"] == "BOTH_DOMAINS_IMPROVED"
    complete = full["domains"][1]["inference"]
    # A missing reference verdict also leaves a positive guarded result intact.
    rows[15] = rows[15].model_copy(update={"verdict": "needs_review"})
    assert freeze_pair(batch, rows)["inference"] == full["inference"]
    for coverage in (True, False):
        changed = rows.copy()
        if coverage:
            # Remove A evidence from one quarter of the first domain.
            subset = {
                pin.run_id
                for pin in batch.runs
                if pin.arm_code == "A" and pin.member_id.int <= 16
            }
            for i, row in enumerate(rows):
                if row.run_id in subset:
                    changed[i] = row.model_copy(update={"evidence_result": "no_trace"})
            reason = "INSUFFICIENT_OBSERVATION"
        else:
            changed[5] = rows[5].model_copy(update={"verdict": "needs_review"})
            reason = "INCOMPLETE_PAIRS"
        frozen = freeze_pair(batch, changed)
        assert frozen["inference"]["effect"] == "NOT_ESTABLISHED"
        assert frozen["inference"]["family_size"] == 2
        first, second = frozen["domains"]
        assert reason in first["inference"]["reasons"]
        assert first["inference"]["adjusted_p_value"] is None
        assert second["inference"] == complete
        assert complete["effect"] == "PRACTICAL_GAIN"
        assert complete["adjusted_p_value"] == 2 * complete["p_value"]


def test_global_execution_failures_block_both_domains(freeze_pair):
    batch, rows = _paired_study(plan=guarded_parameters())
    with pytest.raises(ValueError, match="synthetic execution"):
        freeze_pair(batch, [rows[0].model_copy(update={"synthetic": True}), *rows[1:]])
    for key in ("strict_pair", "strict_reference", "metering", "approval"):
        reports.strict_pair.return_value = key != "strict_pair"
        reports.strict_reference.return_value = key != "strict_reference"
        blocked = batch.model_copy(
            update={
                "metering_complete": key != "metering",
                "classification": "EXPLORATORY"
                if key == "approval"
                else "CONFIRMATORY",
            }
        )
        frozen = freeze_pair(blocked, rows)
        assert frozen["classification"] == "EXPLORATORY"
        for domain in frozen["domains"]:
            assert domain["inference"]["reasons"] == ["EXPLORATORY_EXECUTION"]
            assert domain["inference"]["status"] == "DESCRIPTIVE"
    reports.strict_pair.return_value = True
    reports.strict_reference.return_value = True
    incomplete = tuple(
        pin.model_copy(update={"query_tokens": None}) if pin.arm_code == "D" else pin
        for pin in batch.runs
    )
    assert any(pin.query_tokens is None for pin in incomplete)
    frozen = freeze_pair(batch.model_copy(update={"runs": incomplete}), rows)
    assert frozen["classification"] == "EXPLORATORY"
    assert frozen["metering_complete"] is False
    assert all(
        domain["inference"]["reasons"] == ["EXPLORATORY_EXECUTION"]
        for domain in frozen["domains"]
    )
    # Authorization is pinned on every case, including the optional reference.
    rows[15] = rows[15].model_copy(
        update={"authorization_digest": "sha256:" + "2" * 64}
    )
    with pytest.raises(ValueError, match="case identity mismatch"):
        freeze_pair(batch, rows)
