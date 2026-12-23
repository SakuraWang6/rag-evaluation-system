"""Exercise the actual custodian entry points without a model or a provider."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

from rag_eval.cli import main
from rag_eval.contracts.wire import WorkerHealthV2, WorkerIdentityV2
from rag_eval.datasets.curation import curation_store
from rag_eval.evaluation import answers
from rag_eval.managed import deployment, engine
from rag_eval.managed.admission import resolve
from rag_eval.managed.bindings import binding
from rag_eval.managed.research import managed_models, measured_fields
from rag_eval.runs.plans import digest_json
from rag_eval.service import PlatformService
from rag_eval.storage.layout import PlatformPaths
from tests.rag_eval_platform.test_curation_cli import _papers

SECRET = "controlled-" + "s" * 32


def config(tmp: Path, candidate: str | None = None) -> Path:
    return write_config(
        tmp,
        {
            "protocol_version": "hybrid-version/1" if candidate else "development/1",
            "verified_at": "2026-09-01T00:00:00Z",
            "workers": {
                code: {
                    "python_executable": executable,
                    "connection_id": f"installed-{code}",
                }
                for code, executable in (
                    [("baseline", sys.executable), ("candidate", candidate)]
                    if candidate
                    else [("dev", sys.executable)]
                )
            },
            "models": {
                "llm": {"model": "test-chat", "provider": "mock", "revision": "r1"},
                "embedding": {
                    "model": "test-embed",
                    "provider": "mock",
                    "revision": "r1",
                    "dimensions": 1536,
                },
            },
        },
    )


def write_config(tmp, data):
    file = tmp / (data["protocol_version"].split("/")[0] + ".json")
    file.write_text(json.dumps(data))
    return file


def _probe(service, provider, command):
    assert set(command.environment) <= {
        "RAG_EVAL_MANAGED_MODELS",
        "RAG_EVAL_MANAGED_WORKER",
        "RAG_EVAL_CONNECTION_MODE",
        "TIKTOKEN_CACHE_DIR",
        "LLM_BINDING",
        "LLM_MODEL",
        "QUERY_LLM_BINDING",
        "QUERY_LLM_MODEL",
        "EMBEDDING_BINDING",
        "EMBEDDING_MODEL",
    }
    return WorkerHealthV2(
        ready=True,
        status="ok",
        identity=WorkerIdentityV2(
            adapter_id="hybrid-rag",
            system_id="hybrid-rag",
            adapter_version="1.0",
            system_version="2.0"
            if "variant" in str(command.python_executable)
            else "1.0",
        ),
        details={
            "model_transport": "gateway",
            "managed_models_digest": digest_json(
                json.loads(command.environment["RAG_EVAL_MANAGED_MODELS"])
            ),
        },
    )


@pytest.fixture
def custodian(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("RAG_EVAL_SERVICE_SECRET", SECRET)
    monkeypatch.setattr(deployment, "probe_worker", _probe)
    monkeypatch.setattr(engine, "probe_worker", _probe)
    home = tmp_path / "controlled"

    def cli(*args, status=0):
        result = main(["--home", str(home), *map(str, args)])
        capture = capsys.readouterr()
        assert result == status, capture.err
        if status:
            assert not capture.out
            assert SECRET not in capture.err
            return None
        return json.loads(capture.out)

    cli("init", "--managed")
    service = PlatformService(PlatformPaths(home), managed_secret=SECRET)
    return cli, service


def plans(suite, deploy):
    return [
        "create-suite-plans",
        suite["suite_key"],
        suite["revision"],
        "--digest",
        suite["manifest_digest"],
        "--deployment",
        deploy["deployment_digest"],
        "--seed",
        17,
    ]


def test_custodian_freezes_primary_scope_without_dropping_refusal_only_documents(
    custodian, tmp_path
):
    cli, service = custodian
    args = _papers(tmp_path)
    source, metadata = Path(args[1]), Path(args[3])
    data = json.loads(source.read_text())
    data["Ice floes"]["qas"][0]["answers"][0]["answer"] = {
        "unanswerable": True,
        "evidence": [],
    }
    source.write_text(json.dumps(data))
    record = json.loads(metadata.read_text())
    record["source_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    metadata.write_text(json.dumps(record))
    (sealed,) = cli(*args, "--managed", "--split", "sealed_test")["suites"]
    deploy = cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    result = cli(*plans(sealed, deploy))
    counts = []
    for row in result["plans"]:
        admission = resolve(service, row["experiment_id"])
        (case_id,) = admission.plan.case_ids
        scope = admission.metadata()["primary_scope"]
        counts.append(scope["answerable_cases"])
        assert scope == admission.plan.primary_scope.model_dump(mode="json")
        assert scope["scope_digest"] == digest_json({case_id: bool(counts[-1])})
    assert sorted(counts) == [0, 0, 1, 1]
    assert "primary_scope" not in json.dumps(result)


def test_controlled_cli_binds_complete_sealed_matrix_and_keeps_public_catalog_clean(
    custodian, tmp_path, monkeypatch
):
    cli, service = custodian
    dev, sealed = cli(*_papers(tmp_path), "--managed", "--holdout-families", 1)[
        "suites"
    ]
    deploy = cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    args = plans(sealed, deploy)
    cli(*args, "--owner", "researcher", status=2)
    cli(*plans(dev, deploy), status=2)
    cli(*plans({**sealed, "revision": 2}, deploy), status=2)
    cli(*plans({**sealed, "manifest_digest": "0" * 64}, deploy), status=2)
    assert service.resolved_run_plans.list() == service.experiments.list() == []
    result = cli(*args)
    assert result == cli(*args)
    assert set(result) == {"suite_key", "revision", "manifest_digest", "plans"}
    assert {p["arm_code"] for p in result["plans"]} == {"baseline", "candidate"}
    for row in result["plans"]:
        assert set(row) == {"arm_code", "experiment_id"}
        admission = resolve(service, row["experiment_id"])
        assert admission.split == "sealed_test"
        assert admission.suite_binding["manifest_digest"] == sealed["manifest_digest"]
        assert admission.suite_binding["arm_code"] == row["arm_code"]
        assert admission.suite_binding["plan_count"] == len(result["plans"])
        assert admission.research.pin and admission.experiment.formal
        metadata = admission.metadata()
        assert type(metadata["temperature"]) is int and metadata["temperature"] == 0
        query = admission.plan.query_config
        assert metadata["retrieval_candidate_k"] == query.retrieval_candidate_k == 20
        assert metadata["final_context_k"] == query.final_context_k == 5
        assert metadata["max_context_tokens"] == query.max_context_tokens == 12000
        assert "ranked_cutoff" not in metadata
        assert (
            metadata["scorer_digest"]
            == admission.plan.metric_descriptors[0].scorer_digest
        )
        assert (
            metadata["research"]["system_version"]
            == admission.research.pin.worker.system_version
        )
        with pytest.raises(FileNotFoundError):
            service.formal_datasets.releases.get(
                admission.experiment.dataset_release_id
            )
    cli("verify-suite", sealed["suite_key"], 1, status=2)
    cli("create-experiment", "does-not-exist", status=2)
    cli("quick-demo", "--managed", status=2)
    monkeypatch.setenv("RAG_EVAL_SERVICE_SECRET", "wrong" * 10)
    cli(*args, status=2)
    cli("verify-suite", sealed["suite_key"], 1, "--managed", status=2)
    monkeypatch.delenv("RAG_EVAL_SERVICE_SECRET")
    cli(*args, status=2)


def test_plan_batch_rolls_back_and_rejects_member_or_installation_drift(
    custodian, tmp_path, monkeypatch
):
    cli, service = custodian
    (suite,) = cli(*_papers(tmp_path), "--managed", "--split", "sealed_test")["suites"]
    deploy = cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    args = plans(suite, deploy)
    original = type(service.experiments).create
    written = []

    def fail_after_first_member(store, experiment):
        written.append(experiment.experiment_id)
        if len(written) == 3:
            raise OSError("storage unavailable")
        return original(store, experiment)

    with monkeypatch.context() as patch:
        patch.setattr(type(service.experiments), "create", fail_after_first_member)
        cli(*args, status=2)
    assert len(written) == 3
    assert service.experiments.list() == service.resolved_run_plans.list() == []
    assert not (service.paths.home / "managed/plan-batches").exists()
    assert len(cli(*args)["plans"]) == 4
    marker = next((service.paths.home / "managed/plan-batches").glob("*.json"))
    payload = marker.read_bytes()
    marker.write_bytes(payload.replace(b'"revision":1', b'"revision":2'))
    with pytest.raises(ValueError, match="frozen batch"):
        resolve(service, written[0])
    cli(*args, status=2)
    marker.write_bytes(payload)
    connection = service.products.get_connection("installed-candidate")
    service.products.save_connection(
        connection.model_copy(update={"request_timeout_seconds": 123})
    )
    cli(*args[:-1], 27, status=2)
    assert (
        len(service.experiments.list()) == len(service.resolved_run_plans.list()) == 4
    )
    with pytest.raises(ValueError, match="changed after admission"):
        resolve(service, written[1])
    service.products.save_connection(connection)
    store = curation_store(service)
    last = store.verify(suite["suite_key"], 1).members[-1]
    benchmark = store.formal.resolve_native_benchmark(last.release_id)
    benchmark.original_docx_path.write_bytes(b"changed")
    cli(*args[:-1], 28, status=2)
    assert (
        len(service.experiments.list()) == len(service.resolved_run_plans.list()) == 4
    )


def test_managed_dev_cli_binds_owner_and_never_promotes_development(
    custodian, tmp_path
):
    cli, service = custodian
    deploy = cli("managed-deploy", config(tmp_path))
    assert cli("managed-deploy", config(tmp_path)) == deploy
    dev, sealed = cli(*_papers(tmp_path), "--managed", "--holdout-families", 1)[
        "suites"
    ]
    cli(*plans(sealed, deploy), status=2)
    cli(*plans(dev, deploy), status=2)
    for suite in [dev, *cli("quick-demo", "--managed", "--build-only")]:
        (item,) = cli(*plans(suite, deploy), "--owner", "owner")["plans"]
        admitted = resolve(service, item["experiment_id"])
        assert item["plan_digest"] == admitted.reference.digest
        assert admitted.split == "dev" and not admitted.experiment.formal
        assert admitted.suite_binding["owner_id"] == "owner"
        assert admitted.research.pin.required_models == (
            "mock/test-chat@r1",
            "mock/test-embed@r1",
        )


def test_dev_plans_preserve_frozen_batches_across_scorer_upgrades(
    custodian, tmp_path, monkeypatch
):
    cli, service = custodian
    deploy = cli("managed-deploy", config(tmp_path))
    suite = cli("quick-demo", "--managed", "--build-only")[0]
    args = [*plans(suite, deploy), "--owner", "owner"]
    (old,) = cli(*args)["plans"]
    previous = resolve(service, old["experiment_id"])
    path = service.paths.home / "managed/plan-batches"
    marker = next(path.glob("*.json"))
    frozen = marker.read_bytes()

    with monkeypatch.context() as patch:
        patch.setattr(answers, "ANSWER_SCORER_DIGEST", "sha256:" + "0" * 64)
        (new,) = cli(*args)["plans"]
        assert old["experiment_id"] != new["experiment_id"]
        assert marker.read_bytes() == frozen
        assert len(list(path.glob("*.json"))) == 2
        assert cli(*args)["plans"] == [new]
        current = resolve(service, new["experiment_id"])
        assert current.suite_binding["manifest_digest"] == suite["manifest_digest"]
        assert "scorer_digest" not in current.metadata()["suite_binding"]
        assert current.plan.metric_descriptors != previous.plan.metric_descriptors
        with pytest.raises(ValueError, match="managed plan identity drift"):
            resolve(service, old["experiment_id"])

    assert cli(*args)["plans"] == [old]
    assert resolve(service, old["experiment_id"]).reference == previous.reference


def test_admission_rejects_truncated_or_changed_batch(custodian, tmp_path):
    cli, service = custodian
    (suite,) = cli(*_papers(tmp_path), "--managed", "--split", "sealed_test")["suites"]
    deploy = cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    result = cli(*plans(suite, deploy))
    first, *_, last = (row["experiment_id"] for row in result["plans"])
    marker = next((service.paths.home / "managed/plan-batches").glob("*.json"))
    original = marker.read_bytes()
    admitted = resolve(service, first)
    for change in ("missing", "digest", "other_arm"):
        payload = json.loads(original)
        entries = payload["plans"]
        if change == "missing":
            del entries[last]
        elif change == "digest":
            entries[last] = "sha256:" + "f" * 64
        else:
            entries[last + "_replacement"] = entries.pop(last)
        if change != "digest":
            payload["matrix_digest"] = digest_json(
                {"batch": payload["batch"], "plans": entries}
            )
        marker.write_text(json.dumps(payload))
        with pytest.raises(ValueError, match="frozen batch"):
            resolve(service, first)
    marker.write_bytes(original)
    assert resolve(service, first).suite_binding == admitted.suite_binding


def test_development_admission_rechecks_pinned_import_bytes(custodian, tmp_path):
    cli, service = custodian
    (dev,) = cli(*_papers(tmp_path), "--managed", "--split", "dev")["suites"]
    deploy = cli("managed-deploy", config(tmp_path))
    plan = cli(*plans(dev, deploy), "--owner", "owner")["plans"][0]
    admitted = resolve(service, plan["experiment_id"])
    root = curation_store(service).formal.releases.root
    source = next((root / "public-imports" / "sources").glob("*.json"))
    original = source.read_bytes()
    source.write_bytes(b"[]")
    with pytest.raises(ValueError, match="source checksum"):
        resolve(service, plan["experiment_id"])
    source.write_bytes(original)
    assert resolve(service, plan["experiment_id"]).reference == admitted.reference


def test_unversioned_scorer_batch_is_read_only(tmp_path):
    fields = {
        "suite_key": "fixture",
        "revision": 1,
        "manifest_digest": "2" * 64,
        "deployment_digest": "sha256:" + "3" * 64,
        "owner_id": None,
        "seed": 17,
        "repetitions": 2,
    }
    digest = digest_json(fields)
    experiment_id = f"mp-{digest[7:]}-0-A"
    plan_digest = "sha256:" + "4" * 64
    marker = tmp_path / "managed/plan-batches" / f"{digest[7:]}.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({"batch": fields, "plans": {experiment_id: plan_digest}})
    )
    original = marker.read_bytes()
    with pytest.raises(ValueError, match="scorer_digest"):
        binding(
            tmp_path,
            experiment_id,
            plan_digest,
            "sha256:" + "5" * 64,
            seed=17,
            repetitions=2,
        )
    assert marker.read_bytes() == original


def test_pinned_vector_size_survives_deployment_planning_and_admission(
    custodian, tmp_path
):
    cli, service = custodian
    file = config(tmp_path)
    data = json.loads(file.read_text())
    for role, value in (
        ("llm", 1024),
        ("llm", None),
        ("embedding", None),
        ("embedding", "1024"),
        ("embedding", True),
        ("embedding", 0),
        ("embedding", 65537),
    ):
        data["models"][role]["dimensions"] = value
        cli("managed-deploy", write_config(tmp_path, data), status=2)
        del data["models"][role]["dimensions"]
    cli("managed-deploy", write_config(tmp_path, data), status=2)
    data["models"]["embedding"]["dimensions"] = 1024
    deployed = cli("managed-deploy", write_config(tmp_path, data))
    suite = cli("quick-demo", "--managed", "--build-only")[0]
    (row,) = cli(*plans(suite, deployed), "--owner", "owner")["plans"]
    admitted = resolve(service, row["experiment_id"])
    experiment = admitted.experiment
    assert experiment.adapter_config["embedding_dimension"] == 1024
    assert admitted.research.metadata(experiment)["embedding_dimension"] == 1024
    routes = managed_models(experiment)
    assert (
        routes["embedding"]["dimensions"] == 1024 and "dimensions" not in routes["llm"]
    )
    assert measured_fields(experiment)["managed_models_digest"] == digest_json(routes)
    assert measured_fields(experiment)["embedding_dimension"] == 1024
    changed = experiment.model_copy(deep=True)
    changed.adapter_config["embedding_dimension"] = 1536
    assert digest_json(managed_models(changed)) != digest_json(routes)


def test_sealed_seed_and_scorer_publish_independent_batches_under_one_manifest(
    custodian, tmp_path, monkeypatch
):
    cli, service = custodian
    _, sealed = cli(*_papers(tmp_path), "--managed", "--holdout-families", 1)["suites"]
    deploy = cli("managed-deploy", config(tmp_path, "/variant/bin/python"))
    args = plans(sealed, deploy)
    original = cli(*args)
    changed = cli(*args[:-1], 18)
    directory = service.paths.home / "managed/plan-batches"
    originals = {path: path.read_bytes() for path in directory.glob("*.json")}
    assert len(originals) == 2
    for seed, batch in [(17, original), (18, changed)]:
        for item in batch["plans"]:
            admission = resolve(service, item["experiment_id"])
            assert admission.plan.seed == seed
            assert (
                admission.suite_binding["manifest_digest"] == sealed["manifest_digest"]
            )
    with monkeypatch.context() as patch:
        patch.setattr(answers, "ANSWER_SCORER_DIGEST", "sha256:" + "0" * 64)
        upgraded = cli(*args)
        assert upgraded["manifest_digest"] == original["manifest_digest"]
        assert len(list(directory.glob("*.json"))) == 3
        assert all(path.read_bytes() == data for path, data in originals.items())
        for row in upgraded["plans"]:
            assert resolve(service, row["experiment_id"]).plan.seed == 17
        for row in original["plans"] + changed["plans"]:
            with pytest.raises(ValueError, match="managed plan identity drift"):
                resolve(service, row["experiment_id"])
    assert cli(*args) == original
    assert cli(*args[:-1], 18) == changed
