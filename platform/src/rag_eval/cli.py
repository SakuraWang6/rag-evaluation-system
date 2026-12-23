"""Local CLI for the standalone RAG evaluation platform."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

import uvicorn

from rag_eval.api import create_app
from rag_eval.artifact_contract import freeze_artifact
from rag_eval.comparison import compare_persisted_runs_v2
from rag_eval.contracts.research import (
    AnalysisContract,
    ComparisonSpec,
    LatencyProtocol,
    ModelLock,
)
from rag_eval.contracts.run import ComparisonTier, ExperimentSpec
from rag_eval.contracts.schema import export_json_schemas
from rag_eval.datasets.blind import validate_blind_layout
from rag_eval.service import PlatformService
from rag_eval.storage.home_access import ManagedHomeError
from rag_eval.storage.layout import PlatformPaths
from rag_eval.systems import SystemRegistration


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path)
    subparsers = parser.add_subparsers(dest="command", required=True)
    init = subparsers.add_parser("init")
    deployment = subparsers.add_parser("managed-deploy", help="pin an operator-reviewed gateway deployment")
    deployment.add_argument("config", type=Path)
    planning = subparsers.add_parser("create-suite-plans", help="freeze all controlled member plans")
    planning.add_argument("suite_key")
    planning.add_argument("revision", type=int)
    planning.add_argument("--digest", required=True)
    planning.add_argument("--deployment", required=True, help="managed-deploy digest")
    planning.add_argument("--owner", help="required researcher subject for development only")
    planning.add_argument("--seed", type=int, required=True)
    planning.add_argument("--repetitions", type=int, default=1)

    public = subparsers.add_parser(
        "import-public", help="project a reviewed QASPER or TAT-QA JSON file and freeze suites"
    )
    public.add_argument("source", type=Path)
    public.add_argument("--metadata", type=Path, required=True, help="pinned source and custodian review JSON")
    public.add_argument("--suite-key", help="defaults to the dataset name")
    public.add_argument("--revision", type=int, default=1, help="immutable suite revision")
    public.add_argument("--review-digest", help="require this exact preview import digest before freezing")
    mode = public.add_mutually_exclusive_group()
    mode.add_argument("--split", choices=["dev", "sealed_test"], default="dev")
    mode.add_argument("--holdout-families", type=int, help="reserve N untouched families before development")
    mode.add_argument("--record-development-contact", action="store_true", help="record prior use without a suite")
    mode.add_argument("--review-output", type=Path, help="write a private preview of Gold, coordinates and exclusions only")

    suite = subparsers.add_parser("verify-suite", help="verify a frozen suite and its family isolation")
    suite.add_argument("suite_key")
    suite.add_argument("revision", type=int)
    suite.add_argument("--digest", help="expected manifest SHA-256")
    suite.add_argument(
        "--history-only",
        action="store_true",
        help="read the frozen receipt and conflict status without certifying eligibility",
    )
    incidents = subparsers.add_parser(
        "suite-conflicts", help="list private family overlap incidents"
    )
    incidents.add_argument(
        "--audit-output", type=Path, help="create a private custodian audit file"
    )
    review = subparsers.add_parser(
        "review-conflict", help="record one immutable custodian decision"
    )
    review.add_argument("conflict_digest")
    review.add_argument(
        "--decision", required=True, choices=["false_link", "confirmed"]
    )
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reason", required=True)

    demo = subparsers.add_parser("quick-demo", help="build and verify ten synthetic development cases")
    demo.add_argument("--build-only", action="store_true", help="freeze suites without running the fake worker")

    for command in (init, public, suite, incidents, review, demo):
        command.add_argument("--managed", action="store_true", help="use a dedicated controlled home")

    system = subparsers.add_parser("register-system")
    system.add_argument("system_id")
    system.add_argument("adapter_id")
    system.add_argument("adapter_factory")
    system.add_argument("--python", default=sys.executable)
    system.add_argument("--environment-json", default="{}")
    system.add_argument("--timeout", type=float, default=180.0)

    fake = subparsers.add_parser("register-fake")
    fake.add_argument("--python", default=sys.executable)
    fake.add_argument("--pythonpath")

    experiment = subparsers.add_parser("create-experiment")
    experiment.add_argument("spec", type=Path)

    run = subparsers.add_parser("run")
    run.add_argument("experiment_id")

    compare = subparsers.add_parser("compare")
    compare.add_argument("tier", choices=[item.value for item in ComparisonTier])
    compare.add_argument("run_ids", nargs="+")
    compare.add_argument("--spec", type=Path)

    lock = subparsers.add_parser("freeze-model-lock")
    lock.add_argument("source", type=Path)
    lock.add_argument("destination", type=Path)

    latency = subparsers.add_parser("freeze-latency-protocol")
    latency.add_argument("source", type=Path)
    latency.add_argument("destination", type=Path)

    analysis = subparsers.add_parser("freeze-analysis-contract")
    analysis.add_argument("source", type=Path)
    analysis.add_argument("destination", type=Path)

    comparison_spec = subparsers.add_parser("freeze-comparison-spec")
    comparison_spec.add_argument("source", type=Path)
    comparison_spec.add_argument("destination", type=Path)

    blind = subparsers.add_parser("validate-blind-layout")
    blind.add_argument("public_root", type=Path)
    blind.add_argument("sealed_root", type=Path)

    verify = subparsers.add_parser("verify-run")
    verify.add_argument("run_id")

    schemas = subparsers.add_parser("export-schemas")
    schemas.add_argument("output", type=Path)

    serve = subparsers.add_parser("serve")
    serve.add_argument("--managed-worker", action="store_true", help="only serve Java-managed executions")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run(args)
    except ManagedHomeError as exc:
        print(f"{args.command}: {exc}", file=sys.stderr)
        return 2


def _controlled(paths: PlatformPaths, args: argparse.Namespace) -> object:
    from rag_eval.datasets.curation import run_dataset_command
    from rag_eval.evaluation.unified.scorer import scorer_source_digest
    from rag_eval.managed.bindings import PlanRequest
    from rag_eval.managed.deployment import Configuration, provision
    from rag_eval.managed.engine import _exclusive
    from rag_eval.managed.planning import create_plans

    secret = os.environ.get("RAG_EVAL_SERVICE_SECRET")
    if not secret or len(secret.encode()) < 32 or not secret.strip():
        raise ManagedHomeError
    if (
        args.command == "init" and paths.home.exists() and any(paths.home.iterdir())
        and not (paths.home / ".rag-eval-managed-v1").is_file()
    ):
        raise ManagedHomeError
    service = PlatformService(paths, managed_secret=secret, automatic_semantic_reviews=False)
    if args.command == "init":
        service.home_access.protect(secret)
        return {"managed": True}
    service.home_access.require_managed()
    with _exclusive(paths.home / "managed" / "custodian.lock"):
        if args.command == "managed-deploy":
            return provision(service, Configuration.model_validate_json(args.config.read_bytes()))
        if args.command == "create-suite-plans":
            return create_plans(service, PlanRequest(
                suite_key=args.suite_key, revision=args.revision,
                manifest_digest=args.digest.removeprefix("sha256:"),
                deployment_digest=args.deployment, owner_id=args.owner,
                scorer_digest=scorer_source_digest(),
                seed=args.seed, repetitions=args.repetitions,
            ))
        if args.command == "quick-demo" and not args.build_only:
            raise ValueError("controlled quick-demo only supports --build-only")
        return run_dataset_command(service, args)


def _run(args: argparse.Namespace) -> int:
    paths = PlatformPaths(args.home.expanduser() if args.home else PlatformPaths.from_environment().home)
    if getattr(args, "managed", False) or args.command in {"managed-deploy", "create-suite-plans"}:
        try:
            result = _controlled(paths, args)
        except ManagedHomeError:
            raise
        except (ValueError, OSError, RuntimeError, KeyError, sqlite3.Error) as exc:
            # Controlled errors may otherwise print source values, paths or credentials.
            print(f"{args.command}: controlled operation rejected ({type(exc).__name__})", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command in {
        "import-public",
        "verify-suite",
        "suite-conflicts",
        "review-conflict",
        "quick-demo",
    }:
        from rag_eval.datasets.curation import run_dataset_command

        try:
            result = run_dataset_command(
                PlatformService(paths, automatic_semantic_reviews=False), args
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"{args.command}: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    internal = args.command == "verify-run" or (
        args.command == "serve" and args.managed_worker
    )
    service = PlatformService(
        paths,
        managed_secret=os.environ.get("RAG_EVAL_SERVICE_SECRET") if internal else None,
    )
    if args.command == "init":
        print(paths.home)
    elif args.command == "register-system":
        environment = json.loads(args.environment_json)
        registration = SystemRegistration(
            system_id=args.system_id,
            adapter_id=args.adapter_id,
            adapter_factory=args.adapter_factory,
            # Keep a virtual-environment interpreter symlink intact. Resolving it
            # selects the base interpreter and silently loses worker-only packages.
            python_executable=str(Path(args.python).expanduser().absolute()),
            environment=environment,
            request_timeout_seconds=args.timeout,
        )
        print(service.systems.register(registration))
    elif args.command == "register-fake":
        environment = {}
        if args.pythonpath:
            environment["PYTHONPATH"] = args.pythonpath
        registration = SystemRegistration(
            system_id="fake-rag",
            adapter_id="fake",
            adapter_factory="rag_eval.adapters.fake:create_worker_definition",
            python_executable=str(Path(args.python).expanduser().absolute()),
            environment=environment,
        )
        print(service.systems.register(registration))
    elif args.command == "create-experiment":
        experiment = ExperimentSpec.model_validate_json(args.spec.read_text(encoding="utf-8"))
        service.admit_new_public_experiment(experiment)
        print(service.experiments.create(experiment))
    elif args.command == "run":
        experiment = service.experiments.get(args.experiment_id)
        job = service.queue_new_public_experiment(experiment)
        service.supervisor.run_once()
        print(service.jobs.get(job.job_id).model_dump_json(indent=2))
    elif args.command == "compare":
        spec = (
            ComparisonSpec.model_validate_json(args.spec.read_text(encoding="utf-8"))
            if args.spec
            else None
        )
        decision = compare_persisted_runs_v2(
            service, args.run_ids, ComparisonTier(args.tier), spec=spec
        )
        print(json.dumps(asdict(decision), default=str, indent=2))
        return 0 if decision.compatible else 2
    elif args.command == "verify-run":
        verification = service.run_history.artifact_overview(
            args.run_id
        ).verification
        print(verification.model_dump_json(indent=2))
        return 0 if verification.valid else 2
    elif args.command == "freeze-model-lock":
        lock = ModelLock.model_validate_json(args.source.read_text(encoding="utf-8"))
        digest = freeze_artifact(lock, args.destination)
        print(json.dumps({"path": str(args.destination), "digest": digest}, indent=2))
    elif args.command == "freeze-latency-protocol":
        protocol = LatencyProtocol.model_validate_json(
            args.source.read_text(encoding="utf-8")
        )
        digest = freeze_artifact(protocol, args.destination)
        print(json.dumps({"path": str(args.destination), "digest": digest}, indent=2))
    elif args.command == "freeze-analysis-contract":
        contract = AnalysisContract.model_validate_json(
            args.source.read_text(encoding="utf-8")
        )
        digest = freeze_artifact(contract, args.destination)
        print(json.dumps({"path": str(args.destination), "digest": digest}, indent=2))
    elif args.command == "freeze-comparison-spec":
        comparison_spec = ComparisonSpec.model_validate_json(
            args.source.read_text(encoding="utf-8")
        )
        digest = freeze_artifact(comparison_spec, args.destination)
        print(json.dumps({"path": str(args.destination), "digest": digest}, indent=2))
    elif args.command == "validate-blind-layout":
        report = validate_blind_layout(args.public_root, args.sealed_root)
        print(
            json.dumps(
                {
                    "public_root": str(report.public_root),
                    "sealed_root": str(report.sealed_root),
                    "sealed_bundle_digest": report.protocol.sealed_bundle_digest,
                },
                indent=2,
            )
        )
    elif args.command == "export-schemas":
        for path in export_json_schemas(args.output):
            print(path)
    elif args.command == "serve":
        if args.host != "127.0.0.1":
            raise SystemExit("the local-first server binds only to 127.0.0.1")
        uvicorn.run(create_app(service, managed=args.managed_worker), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
