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
from rag_eval.comparison import (
    ArtifactComparisonRunV2,
    validate_artifact_comparison_v2,
)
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
    subparsers.add_parser("init")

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

    demo = subparsers.add_parser("quick-demo", help="build and verify ten synthetic development cases")
    demo.add_argument("--build-only", action="store_true", help="freeze suites without running the fake worker")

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


def _run(args: argparse.Namespace) -> int:
    paths = PlatformPaths(args.home.expanduser() if args.home else PlatformPaths.from_environment().home)
    if args.command in {"import-public", "verify-suite", "quick-demo"}:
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
        runs = [
            ArtifactComparisonRunV2(
                record=service.run_history.get(run_id),
                plan=service.run_history.plan(run_id),
            )
            for run_id in args.run_ids
        ]
        summaries = {
            run.run_id: service.run_history.artifact_comparison_summary(
                run.run_id
            )
            for run in runs
        }
        decision = validate_artifact_comparison_v2(
            runs,
            ComparisonTier(args.tier),
            summaries=summaries,
            spec=spec,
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
