"""Request bodies and validation for the local evaluation HTTP API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rag_eval.authoring.models import AnswerEvidenceCandidate, DiscoveryMethod
from rag_eval.authoring.quality import AssessmentResult, HumanQualityDecisionInput
from rag_eval.contracts.research import ComparisonSpec
from rag_eval.contracts.run import ComparisonTier, RuntimeModelSelection
from rag_eval.llm import LLMProviderKind, LLMStage
from rag_eval.products import EvaluationDraft, ProductMode, SystemConnection
from rag_eval.reviews import AnswerSupportVerdict, CaseReviewVerdict
from rag_eval.runtime_admission import require_no_public_corpus_selector


class APIModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SystemConnectionRequest(APIModel):
    connection: SystemConnection
    secrets: dict[str, str] = {}
    # Existing records require an exact compare-and-swap token so a stale
    # browser tab cannot silently replace a newer system connection.
    expected_updated_at: datetime | None = None

    @model_validator(mode="after")
    def validate_native_route(self) -> SystemConnectionRequest:
        require_no_public_corpus_selector(self.connection.adapter_overrides)
        return self


class LLMProviderRequest(APIModel):
    provider_id: str
    display_name: str
    kind: LLMProviderKind
    endpoint: str
    model: str = ""
    embedding_model: str | None = None
    enabled: bool = True


class LLMStageBindingRequest(APIModel):
    stage: LLMStage
    provider_id: str
    model: str | None = None
    enabled: bool = True
    fallback_provider_id: str | None = None


class LLMConfigurationRequest(APIModel):
    # The WebUI edits the whole provider/binding table.  Requiring its loaded
    # base revision prevents a stale tab from replacing a newer table.
    base_revision_id: str = Field(pattern=r"^llm-config-[a-z0-9-]+$")
    providers: list[LLMProviderRequest]
    bindings: list[LLMStageBindingRequest]
    actor: str = "local-user"
    reason: str = "updated model configuration"
    # Keys are provider IDs. Values are accepted only on the write path and
    # are immediately moved to the local SecretStore; never echo them back.
    secrets: dict[str, str] = {}


class EvaluationFinalizeRequest(APIModel):
    preview_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    queue: bool = Field(default=True, strict=True)
    confirm_remote: bool = Field(default=False, strict=True)


class NativeEvaluationDraftRequest(APIModel):
    """Normal product write contract for one release-bound native DOCX run."""

    draft_id: str | None = None
    mode: ProductMode = ProductMode.BASIC
    dataset_release_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    system_id: str = Field(min_length=1)
    connection_id: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$", exclude_if=lambda value: value is None
    )
    profile_id: str = Field(min_length=1)
    profile_version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    display_name: str = ""
    adapter_overrides: dict[str, Any] = Field(default_factory=dict)
    query_overrides: dict[str, Any] = Field(default_factory=dict)
    metric_overrides: dict[str, Any] = Field(default_factory=dict)
    # The browser submits only logical provider IDs and model names.  Endpoint
    # URLs, credentials, provider kinds, and configuration digests are resolved
    # from the server-owned, health-checked LLM catalogue before persistence.
    generation_provider_id: str | None = None
    generation_model: str | None = None
    embedding_provider_id: str | None = None
    embedding_model: str | None = None
    case_ids: list[str] | None = None
    seed: int = 0
    repetitions: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def validate_native_route(self) -> NativeEvaluationDraftRequest:
        require_no_public_corpus_selector(self.adapter_overrides)
        runtime_fields = (
            self.generation_provider_id,
            self.generation_model,
            self.embedding_provider_id,
            self.embedding_model,
        )
        complete = all(
            isinstance(value, str) and value.strip() for value in runtime_fields
        )
        if any(value is not None for value in runtime_fields) and not complete:
            raise ValueError(
                "generation and embedding provider/model selections must be supplied together"
            )
        if complete and "model" in self.adapter_overrides:
            raise ValueError(
                "typed runtime model selections cannot be combined with adapter model overrides"
            )
        return self

    def to_stored_draft(
        self,
        *,
        runtime_model_selection: RuntimeModelSelection | None = None,
    ) -> EvaluationDraft:
        values = self.model_dump(
            mode="python",
            exclude={
                "generation_provider_id",
                "generation_model",
                "embedding_provider_id",
                "embedding_model",
            },
        )
        if self.draft_id is None:
            values.pop("draft_id")
        return EvaluationDraft(
            **values,
            formal=False,
            runtime_model_selection=runtime_model_selection,
        )


class ComparisonRequest(APIModel):
    run_ids: list[str]
    tier: ComparisonTier
    comparison_spec: ComparisonSpec | None = None


class AuthoringDiscoveryRequest(APIModel):
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = Field(default=False, strict=True)
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)


class AuthoringManualRequest(APIModel):
    editor: str = Field(pattern=r"\S")


class AuthoringQuestionRequest(AuthoringManualRequest):
    target_id: str
    question: str
    language: str = "zh-CN"


class AuthoringTargetRequest(APIModel):
    capability: str
    source_object_ids: list[str]
    primary_object_ids: list[str] | None = None
    context_object_ids: list[str] | None = None
    retrieval_route: list[str]
    distractor_object_ids: list[str] = []
    rationale: str = "manual reviewer target"


class AuthoringQuestionGenerationRequest(APIModel):
    target_id: str
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = Field(default=False, strict=True)


class AuthoringBatchGenerationRequest(APIModel):
    target_ids: list[str]
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = Field(default=False, strict=True)
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)


class AuthoringGenerationRetryRequest(APIModel):
    target_ids: list[str] | None = None
    remote_consent: bool = Field(default=False, strict=True)


class AuthoringResolutionRequest(AuthoringManualRequest):
    expected_candidate_version: int = Field(ge=1)
    resolution: AnswerEvidenceCandidate

    @model_validator(mode="after")
    def manual_provenance(self) -> AuthoringResolutionRequest:
        if (
            self.resolution.resolution_method != DiscoveryMethod.MANUAL
            or self.resolution.provider_metadata
        ):
            raise ValueError("manual resolution cannot supply provider provenance")
        return self


class AuthoringResolutionGenerationRequest(APIModel):
    expected_candidate_version: int = Field(ge=1)
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = Field(default=False, strict=True)


class AuthoringReviewRequest(APIModel):
    expected_candidate_version: int = Field(ge=1)
    decision: str
    reviewer: str
    note: str = ""
    edited_question: str | None = None
    edited_resolution: AnswerEvidenceCandidate | None = None
    quality_decision: HumanQualityDecisionInput | None = None


class AuthoringTargetAdmissionReviewRequest(APIModel):
    decision: AssessmentResult
    reviewer: str
    reason: str


class AuthoringTargetBatchAdmissionRequest(APIModel):
    target_ids: list[str] = Field(min_length=1, max_length=50)
    reviewer: str
    reason: str


class AuthoringTargetRevisionRequest(APIModel):
    reviewer: str
    reason: str


class AuthoringQualityJobRequest(APIModel):
    candidate_ids: list[str]
    provider: DiscoveryMethod = DiscoveryMethod.OLLAMA
    seed: int = 0
    remote_consent: bool = Field(default=False, strict=True)
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)


class AuthoringQualityJobRetryRequest(APIModel):
    candidate_ids: list[str] | None = None
    remote_consent: bool = Field(default=False, strict=True)


class AuthoringDiscoveryRetryRequest(APIModel):
    remote_consent: bool = Field(default=False, strict=True)


class AuthoringFormalReleaseRequest(APIModel):
    case_ids: list[str] = Field(min_length=1)
    selection_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    display_name: str | None = None
    release_version: str
    actor: str
    quality_profile: Literal["standard", "successor_pilot"] = "standard"
    known_p0_regressions: list[str] = Field(default_factory=list)


class AuthoringRepresentabilityProfileRequest(APIModel):
    profile_id: str
    system_id: str
    adapter_id: str
    execution_profile_digest: str
    runtime_map: dict[str, Any]


class CaseReviewRequest(APIModel):
    verdict: CaseReviewVerdict
    reviewer: str = "local-reviewer"
    note: str = ""


class AnswerSupportReviewRequest(APIModel):
    verdict: AnswerSupportVerdict
    reviewer: str = "local-reviewer"
    note: str = ""


class SemanticCaseReviewRequest(APIModel):
    remote_consent: bool = Field(default=False, strict=True)


class RunPresentationRequest(APIModel):
    display_name: str
    actor: str = "local-user"
    note: str = ""
