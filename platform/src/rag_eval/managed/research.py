"""Sealed-study capabilities resolved from the controlled home, never request flags."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_eval.adapters.evidence import LightRAGGeneration, adapter_field_digests
from rag_eval.adapters.generation import GenerationOptions
from rag_eval.adapters.query_controls import lightrag_graph_limits
from rag_eval.adapters.target import check_lightrag_target
from rag_eval.adapters.treatments import is_pinned_version as _versioned
from rag_eval.contracts.run import ExperimentSpec
from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.managed.inference import plan_for
from rag_eval.managed.model_routes import validate_dimension
from rag_eval.managed.protocols import (
    VERSION_TREATMENT,
    check_development_profile,
    protocol_for,
)
from rag_eval.runs.plans import ResolvedRunPlanV2, digest_json

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from rag_eval.contracts.native import IngestionReceiptV2, PreparedSystemV2
    from rag_eval.contracts.wire import WorkerHealthV2
    from rag_eval.managed.admission import Policy


LIGHTRAG_FACTORY = "rag_eval_lightrag_adapter.adapter:create_worker_definition"
GATEWAY_FACTORIES = {
    "lightrag": LIGHTRAG_FACTORY,
    "hybrid-rag": "rag_eval_hybrid_rag_adapter.adapter:create_worker_definition",
    "closed-book": "rag_eval_closed_book_adapter.adapter:create_worker_definition",
}


def _dimension(experiment: ExperimentSpec) -> dict[str, int]:
    if experiment.adapter_id == "closed-book":
        if "embedding_dimension" in experiment.adapter_config:
            raise ValueError("closed-book has no embedding route")
        return {}
    if "embedding_dimension" not in experiment.adapter_config:
        raise ValueError("managed retrieval requires a pinned embedding dimension")
    return {
        "embedding_dimension": validate_dimension(
            experiment.adapter_config["embedding_dimension"]
        )
    }


def managed_models(experiment: ExperimentSpec) -> dict[str, dict[str, object]]:
    """Routes for the managed Worker. Never include launch endpoints or secrets."""
    selection = experiment.runtime_model_selection
    if (
        experiment.adapter_id not in GATEWAY_FACTORIES
        or selection is None
        or not _models(experiment)
    ):
        raise ValueError("missing or inconsistent model locks")
    dimensions = _dimension(experiment).get("embedding_dimension")
    return {
        role: {
            **({"dimensions": dimensions} if role == "embedding" else {}),
            "provider": binding.provider_id,
            "model": binding.model,
            "revision": experiment.model_artifacts[role].identity,
            "artifact": experiment.model_artifacts[role].model_dump(mode="json"),
        }
        for role, binding in (
            ("llm", selection.generation),
            ("embedding", selection.embedding),
        )
        if role in experiment.model_artifacts
    }


def native_bindings(experiment: ExperimentSpec) -> dict[str, str]:
    selection = experiment.runtime_model_selection
    if selection is None:
        raise ValueError("native Worker requires frozen routes")
    result = {
        "llm_binding": "openai",
        "llm_model": selection.generation.model,
        "query_llm_binding": "openai",
        "query_llm_model": selection.generation.model,
    }
    if experiment.adapter_id != "closed-book":
        result.update(
            embedding_binding="openai", embedding_model=selection.embedding.model
        )
    return result


def _native_routes_match(experiment: ExperimentSpec) -> bool:
    config = experiment.adapter_config
    try:
        _dimension(experiment)
    except ValueError:
        return False
    model = config.get("model")
    if (
        experiment.runtime_model_selection is None
        or not isinstance(model, dict)
        or config.get("service_url") is not None
        or config.get("enable_rerank", False) is not False
        or config.get("rerank_model") is not None
    ):
        return False
    expected = native_bindings(experiment)
    return all(model.get(k) == v for k, v in expected.items()) and all(
        key in expected or key == "llm_num_ctx" or value is None
        for key, value in model.items()
    )


class WorkerPin(BaseModel):
    """Operator-reviewed deployment. Replacing a Worker or route invalidates admission."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    system_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    worker: WorkerIdentityV2
    model_transport: Literal["gateway"]
    required_models: tuple[str, ...] = Field(min_length=1)

    @property
    def worker_digest(self) -> str:
        return digest_json(self.worker.model_dump(mode="json"))

    def check_reference_receipt(self, receipt: IngestionReceiptV2) -> None:
        if self.worker.adapter_id == "closed-book" and (
            not receipt.details.get("closed_book_no_retrieval")
            or receipt.index_artifact_digest is not None
        ):
            raise ValueError("closed-book reference must not use retrieval")
        if self.worker.adapter_id == "hybrid-rag" and (
            receipt.ingested_documents != 1 or not receipt.index_artifact_digest
        ):
            raise ValueError("hybrid reference requires an observed local build")

    def check_health(self, health: WorkerHealthV2, experiment: ExperimentSpec) -> None:
        if (
            not health.ready
            or health.identity != self.worker
            or health.details.get("model_transport") != self.model_transport
            or self.worker.adapter_id != experiment.adapter_id
            or self.required_models != _models(experiment)
            or health.details.get("managed_models_digest")
            != digest_json(managed_models(experiment))
        ):
            raise ValueError(
                "worker identity or model transport differs from admission"
            )

        if self.worker.adapter_id == "lightrag":
            check_lightrag_target(experiment.adapter_config, health.details)

    def check_prepared(
        self,
        experiment: ExperimentSpec,
        prepared: PreparedSystemV2,
        effective: dict[str, object],
    ) -> None:
        runtime = prepared.runtime_profile
        observation = prepared.observation_profile
        if (
            runtime.system_id != self.worker.system_id
            or runtime.system_version != self.worker.system_version
            or observation.adapter_id != self.worker.adapter_id
            or observation.adapter_version != self.worker.adapter_version
        ):
            raise ValueError("prepared worker differs from the frozen study")
        receipt = getattr(prepared, "ingestion_receipt", None)
        verify_measured_fields(
            experiment,
            adapter_field_digests(experiment.adapter_config, effective),
            receipts=(receipt,) if receipt is not None else (),
        )
        if self.worker.adapter_id != "lightrag":
            self.check_reference_receipt(prepared.ingestion_receipt)


def _frozen_generation(experiment: ExperimentSpec) -> LightRAGGeneration:
    try:
        return LightRAGGeneration.frozen(
            experiment.adapter_config.get("generation"),
            experiment.query_config.get("generation_options", {}),
            managed_seed=experiment.seed,
        )
    except ValueError:
        raise ControlMismatch("generation") from None


def measured_fields(experiment: ExperimentSpec) -> dict[str, object]:
    """Additional mandatory observations beyond the ordinary formal model lock."""
    models = {
        role: artifact.model_dump(mode="json", exclude={"resolved_at"})
        for role, artifact in experiment.model_artifacts.items()
    }
    transport = {
        **_dimension(experiment),
        "model_artifacts": models,
        "model_transport": "gateway",
        "managed_models_digest": digest_json(managed_models(experiment)),
    }
    config = experiment.adapter_config
    controls = {
        "query_mode": config["query_mode"],
        "cache_policy": {"answer": False, "query": False, "llm": False},
    }
    if experiment.adapter_id != "lightrag":
        # prepare() reports the normalized options before per-query overrides.
        # A version comparison may change the build, never these controls.
        generation = GenerationOptions.model_validate(config.get("generation", {}))
        if experiment.adapter_id == "hybrid-rag":
            controls.update(
                enable_rerank=False,
                rerank_binding=config.get("rerank_binding", "lexical_overlap"),
            )
            spec = experiment.comparison_spec
            if spec and spec.treatment_factors == [VERSION_TREATMENT]:
                # The version protocol pins these implementation defaults
                # independently of either build, including symmetric drift.
                controls.update(
                    bm25={"k1": 1.2, "b": 0.75},
                    tokenizer="unicode-word-han-punctuation/1",
                )
            for key in ("chunk_size", "chunk_overlap", "rrf_k"):
                if key in config:
                    controls[key] = config[key]
                elif spec and spec.treatment_factors == [VERSION_TREATMENT]:
                    raise ControlMismatch(key)
        return {
            **transport,
            **controls,
            "model": native_bindings(experiment),
            "generation": generation.for_query(experiment.adapter_id, {}).model_dump(
                mode="json", exclude_none=True
            ),
        }
    return {
        **transport,
        **controls,
        **lightrag_graph_limits(config),
        "generation": _frozen_generation(experiment).normalized(),
        "runtime": native_bindings(experiment),
        "ingestion_policy": {
            "parser": "native",
            "process_options": "F",
            "kg_extraction": True,
            "kg_extraction_model": models["llm"],
        },
        "context_policy": config["context_policy"],
        "target_source_digest": config["expected_target_source_digest"],
    }


class ControlMismatch(ValueError):
    """Expose only a platform-owned control name, never the observed value."""

    def __init__(self, field: str, *, missing: bool = False):
        kind = "MISSING" if missing else "MISMATCH"
        self.code = f"CONTROL_{kind}_{field.upper()}"
        reason = "lacks evidence" if missing else "differs from the frozen study"
        super().__init__(f"prepared worker {reason}: {field}")


def _require_generation(status: str) -> None:
    if status != "verified":
        raise ControlMismatch("generation", missing=status == "missing")


def verify_measured_fields(
    experiment: ExperimentSpec,
    observed: dict[str, str],
    *,
    receipts: Iterable[IngestionReceiptV2] = (),
) -> None:
    """Apply the same typed digest checks before querying and after restart."""
    fields = measured_fields(experiment)
    expected = adapter_field_digests(experiment.adapter_config, fields)
    for key in fields:
        if key == "generation" and experiment.adapter_id == "lightrag":
            fixed = _frozen_generation(experiment)
            _require_generation(
                fixed.evidence(experiment.adapter_config[key], observed.get(key))
            )
            # Every reported build or mount observation must independently
            # match the plan. It cannot replace a missing prepare receipt.
            for receipt in receipts:
                if key in receipt.details:
                    _require_generation(fixed.observation(receipt.details[key]))
        elif observed.get(key) != expected[key]:
            raise ControlMismatch(key)
    # No third model route is registered for the Hybrid version protocol.
    if experiment.adapter_id == "hybrid-rag" and observed.get(
        "rerank_model"
    ) != expected.get("rerank_model"):
        raise ControlMismatch("rerank_model")


def _models(experiment: ExperimentSpec) -> tuple[str, ...]:
    selection = experiment.runtime_model_selection
    if selection is None:
        return ()
    bindings = {"llm": selection.generation}
    if experiment.adapter_id != "closed-book":
        bindings["embedding"] = selection.embedding
    if bindings.keys() != experiment.model_artifacts.keys():
        return ()
    required = []
    for role, route in bindings.items():
        model = experiment.model_artifacts[role]
        if (
            route.provider_kind != "openai_compatible"
            or route.logical_endpoint_ref != f"llm-provider.{route.provider_id}"
            or not model.verified
            or not _versioned(model.identity)
            or model.requested_ref != route.model
        ):
            return ()
        required.append(f"{route.provider_id}/{route.model}@{model.identity}")
    return tuple(required) if len(set(required)) == len(required) else ()


def _eligible(experiment: ExperimentSpec, plan: ResolvedRunPlanV2) -> bool:
    system = plan.system
    config = experiment.adapter_config
    spec = experiment.comparison_spec
    if (
        system.worker_profile_kind != "product_profile"
        or not _versioned(system.worker_profile_version)
        or not plan.query_config.generate_answer
        or config.get("connection_mode", "managed_worker") != "managed_worker"
    ):
        return False
    if (
        system.adapter_factory != GATEWAY_FACTORIES.get(experiment.adapter_id)
        or system.system_id != experiment.adapter_id
        or system.adapter_id != experiment.adapter_id
        or not _native_routes_match(experiment)
    ):
        return False
    if not experiment.formal:
        return (
            spec is None
            and experiment.adapter_id == "hybrid-rag"
            and experiment.connection_id is not None
            and config.get("query_mode") == "hybrid"
        )
    if (
        spec is None
        or spec.analysis_contract_digest != experiment.analysis_contract_digest
        or spec.latency_protocol_digest != experiment.latency_protocol_digest
    ):
        return False
    if experiment.adapter_id != "lightrag":
        mode = {"hybrid-rag": "hybrid", "closed-book": "closed_book"}
        if config.get("query_mode") != mode.get(experiment.adapter_id):
            return False
        if spec.treatment_factors == [VERSION_TREATMENT]:
            return (
                spec.tier == "strict_controlled"
                and spec.model_lock_digest == experiment.model_lock_digest
                and spec.primary_metrics == ["answer_pass_rate"]
                and len(spec.experiment_ids) == 2
                and experiment.experiment_id in spec.experiment_ids
                and experiment.connection_id is not None
                and system.installation_controls_digest is not None
            )
        return True
    try:
        _frozen_generation(experiment)
    except ControlMismatch:
        return False
    return (
        experiment.seed == plan.seed
        and spec.tier == "strict_controlled"
        and spec.model_lock_digest == experiment.model_lock_digest
        and spec.primary_metrics == ["answer_pass_rate"]
        and spec.treatment_factors == ["adapter.context_policy"]
        and len(spec.experiment_ids) == 2
        and experiment.experiment_id in spec.experiment_ids
        and config.get("context_policy")
        == ("native", "protected_text_kg")[
            spec.experiment_ids.index(experiment.experiment_id)
        ]
        and config.get("query_mode") == "mix"
        and re.fullmatch(
            r"sha256:[0-9a-f]{64}", str(config.get("expected_target_source_digest"))
        )
        is not None
    )


@dataclass(frozen=True)
class Research:
    synthetic: bool = False
    pin: WorkerPin | None = None

    @classmethod
    def resolve(
        cls, root: Path, experiment: ExperimentSpec, plan: ResolvedRunPlanV2
    ) -> Research:
        system = plan.system
        if root.is_symlink():
            raise ValueError("invalid managed pin directory")
        if (
            not experiment.formal
            and system.worker_profile_kind == "registered_system"
            and system.adapter_id == "fake"
            and system.system_id == "fake-rag"
            and system.adapter_factory
            == "tests.rag_eval_platform.managed_fixture:worker"
        ):
            path = root / f"{plan.benchmark_release.release_digest}.synthetic"
            return cls(
                synthetic=(
                    not path.is_symlink()
                    and path.is_file()
                    and path.read_text() == plan.original_document.source_sha256
                )
            )
        if not _eligible(experiment, plan):
            return cls()
        digest = digest_json(system.model_dump(mode="json"))
        path = root / f"{digest.removeprefix('sha256:')}.json"
        if path.is_symlink() or not path.is_file():
            return cls()
        pin = WorkerPin.model_validate_json(path.read_bytes())
        if (
            pin.system_digest != digest
            or pin.worker.adapter_id != experiment.adapter_id
            or pin.worker.system_id != experiment.system_id
            or not _versioned(pin.worker.adapter_version)
            or not _versioned(pin.worker.system_version)
            or pin.required_models != _models(experiment)
        ):
            return cls()
        return cls(pin=pin)

    def metadata(self, experiment: ExperimentSpec) -> dict[str, object]:
        spec = experiment.comparison_spec
        version = {}
        if self.pin and spec and spec.treatment_factors == [VERSION_TREATMENT]:
            version = {
                "treatment": VERSION_TREATMENT,
                "version_digest": digest_json(self.pin.worker.system_version),
            }
        return {
            **version,
            **(_dimension(experiment) if self.pin else {}),
            "synthetic": self.synthetic,
            "formal": experiment.formal,
            "identity_pinned": self.pin is not None,
            "adapter_id": experiment.adapter_id,
            **(
                {
                    "system_id": self.pin.worker.system_id,
                    "system_version": self.pin.worker.system_version,
                    "adapter_version": self.pin.worker.adapter_version,
                }
                if self.pin
                else {}
            ),
            "comparison_spec_digest": experiment.comparison_spec_digest,
            "analysis_contract_digest": experiment.analysis_contract_digest,
            "latency_protocol_digest": experiment.latency_protocol_digest,
            "model_lock_digest": experiment.model_lock_digest,
            "experiment_ids": list(spec.experiment_ids) if spec else [],
            "worker_identity_digest": self.pin.worker_digest if self.pin else None,
            "required_models": list(self.pin.required_models) if self.pin else [],
            "generation_model": self.pin.required_models[0] if self.pin else None,
        }

    def validate_policy(
        self, experiment: ExperimentSpec, policy: Policy, *, sealed: bool
    ) -> None:
        extras = policy.model_extra or {}
        if self.synthetic:
            if sealed and plan_for(extras.get("analysis")).data_kind != "SYNTHETIC":
                raise ValueError("a fake Worker cannot execute a public holdout")
            return
        if not self.pin or extras.get("allowed_models") != list(
            self.pin.required_models
        ):
            raise ValueError("unverified managed identity or routes")
        if not sealed:
            check_development_profile(
                experiment.adapter_id,
                experiment.adapter_config.get("query_mode"),
                extras.get("model_profile"),
            )
            return
        analysis = extras.get("analysis")
        plan = plan_for(analysis)
        if plan.data_kind == "PUBLIC_HOLDOUT" and any(
            route.startswith("mock/") for route in self.pin.required_models
        ):
            raise ValueError("mock routes cannot execute a public holdout")
        protocol = protocol_for(analysis)
        spec = experiment.comparison_spec
        if (
            not experiment.formal
            or not spec
            or spec.treatment_factors != [protocol.treatment]
        ):
            raise ValueError("comparison differs from frozen version")
        if len(spec.experiment_ids) != len(protocol.pair):
            raise ValueError("unexpected comparison size")
        if experiment.experiment_id in spec.experiment_ids:
            code = protocol.pair[spec.experiment_ids.index(experiment.experiment_id)]
        else:
            code = next(
                (
                    key
                    for key, role in protocol.roles.items()
                    if role["role"] == "reference"
                    and role["adapter"] == experiment.adapter_id
                ),
                None,
            )
        if code is None or protocol.roles[code]["adapter"] != experiment.adapter_id:
            raise ValueError("adapter outside the registered comparison")
        role = protocol.roles[code]
        if extras.get("model_profile") != role["metering"]:
            raise ValueError("wrong model profile")
        if role["index"] in ("fresh", "none") and policy.index_snapshot is not None:
            raise ValueError("unexpected index sharing")
        if role["index"] in ("source", "mount") and (
            policy.index_snapshot is None
            or experiment.comparison_spec is None
            or list(policy.index_snapshot.experiment_ids)
            != experiment.comparison_spec.experiment_ids
        ):
            raise ValueError("index group differs from preregistered comparison")
