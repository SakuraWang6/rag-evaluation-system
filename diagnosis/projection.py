"""Allowlisted diagnostic data for model context. Never relay free-form text."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Positive = Annotated[int, Field(ge=1, le=99_999_999)]
Count = Annotated[int, Field(ge=0)]
RunId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
CaseId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Identifier = Annotated[
    str, Field(pattern=r"^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$")
]
Category = Literal[
    "CORRECT",
    "PENDING",
    "UNAVAILABLE",
    "INCORRECT_WITH_CONTEXT",
    "INCORRECT_EMPTY_CONTEXT",
    "INCORRECT_CONTEXT_UNAVAILABLE",
]
Location = dict[
    Literal[
        "body_ordinal",
        "paragraph_index",
        "table_index",
        "row_index",
        "column_index",
        "text_start",
        "text_end",
    ],
    Count,
]
Gap = Annotated[
    str,
    Field(
        pattern=r"^(candidate|ranked|context)\.(partial|unknown|truncated|failed|"
        r"unsupported|corrupted|unobserved|no_disclosed_coordinates)$"
    ),
]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Header(Record):
    visibility: Literal["DISCLOSED"]
    study_id: Identifier
    report_digest: Digest


class Run(Record):
    run_id: RunId
    artifact_digest: Digest
    member_id: Identifier
    # Preserve the registered suite label for exact same-domain pairing.
    domain: Literal["qasper", "tatqa", "papers", "science", "finance"]
    arm_code: Literal["A", "B", "C", "D", "baseline", "candidate"]
    answerable: Count
    judged: Count
    correct: Count
    unanswerable: Count
    correct_refusals: Count
    pass_rate: Annotated[float, Field(ge=0, le=1)] | None


class Runs(Header):
    tool: Literal["runs"]
    runs: list[Run] = Field(max_length=8)
    page: Positive
    next_page: Positive | None = None
    total_runs: Count


class Comparison(Header):
    tool: Literal["compare"]
    runs: list[Run] = Field(min_length=2, max_length=2)
    scope: Literal["DOCUMENT"]
    planned: Count
    paired: Count
    missing: Count
    delta: Annotated[float, Field(ge=-1, le=1)] | None
    interpretation: str = Field(exclude=True)


class Position(Record):
    rank: Positive
    locations: list[Location] = Field(min_length=1, max_length=2)


class Stage(Record):
    status: Literal["observed", "unsupported", "unobserved", "failed", "corrupted"]
    completeness: Literal["complete", "partial", "truncated", "unknown"]
    item_count: Count | None = None
    positions: list[Position] | None = Field(default=None, max_length=2)


class Retrieval(Record):
    candidate: Stage
    ranked: Stage
    context: Stage


class Citation(Record):
    run_id: RunId
    artifact_digest: Digest
    case_id: CaseId
    repetition: Positive
    stage: Literal["answer"]
    retrieval: Retrieval


class Finding(Record):
    verdict: Literal["correct", "incorrect", "needs_review", "unavailable"]
    category: Category
    gaps: list[Gap] = Field(max_length=6)
    citation: Citation
    explanation: str = Field(exclude=True)


class Cases(Header):
    tool: Literal["inspect", "failures"]
    scope: Literal["SELECTED_CASES"]
    examined: int = Field(ge=1, le=3)
    groups: dict[Category, list[Finding]]
    page: Positive | None = None
    next_page: Positive | None = None
    limitation: str = Field(exclude=True)
