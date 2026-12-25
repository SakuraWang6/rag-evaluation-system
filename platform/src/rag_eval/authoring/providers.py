"""Structured proposal providers for Authoring; never browser-secret clients."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from typing import Any, Protocol

import httpx

from rag_eval.authoring.quality import REQUIRED_QUALITY_DIMENSIONS, canonical_digest

DEFAULT_OLLAMA_MODEL = "qwen3:4b-instruct"

_CANDIDATE_QUALITY_DIMENSIONS = tuple(
    dimension.value for dimension in REQUIRED_QUALITY_DIMENSIONS
)


def _quality_finding_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "judgment": {
                "type": "string",
                "enum": ["PASS", "WARN", "FAIL", "REVIEW"],
            },
            "reason": {"type": "string"},
            "confidence": {
                "type": "string",
                "enum": ["HIGH", "MEDIUM", "LOW"],
            },
            "needs_human_review": {"type": "boolean", "enum": [True]},
        },
        "required": [
            "judgment",
            "reason",
            "confidence",
            "needs_human_review",
        ],
        "additionalProperties": False,
    }


def _quality_screening_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "judgment": {
                "type": "string",
                "enum": ["POSSIBLY_SUPPORTS", "UNCERTAIN"],
            },
            "reason": {"type": "string"},
            "confidence": {
                "type": "string",
                "enum": ["HIGH", "MEDIUM", "LOW"],
            },
            "needs_human_review": {"type": "boolean", "enum": [True]},
        },
        "required": ["judgment", "reason", "confidence", "needs_human_review"],
        "additionalProperties": False,
    }


def _candidate_quality_format(source: list[dict[str, Any]]) -> dict[str, Any]:
    alternative_ids = sorted(
        {
            str(item.get("alternative_id"))
            for item in (
                source[0].get("alternative_candidates", []) if source else []
            )
            if isinstance(item, dict) and item.get("alternative_id")
        }
    )
    return {
        "type": "object",
        "properties": {
            "overall_reason": {"type": "string"},
            "gold_completeness": {
                "type": "string",
                "enum": ["LIKELY_INCOMPLETE", "HUMAN_REVIEW_REQUIRED"],
            },
            "findings": {
                "type": "object",
                "properties": {
                    dimension: _quality_finding_schema()
                    for dimension in _CANDIDATE_QUALITY_DIMENSIONS
                },
                "required": list(_CANDIDATE_QUALITY_DIMENSIONS),
                "additionalProperties": False,
            },
            "alternative_screenings": {
                "type": "object",
                "properties": {
                    alternative_id: _quality_screening_schema()
                    for alternative_id in alternative_ids
                },
                "required": alternative_ids,
                "additionalProperties": False,
            },
        },
        "required": [
            "overall_reason",
            "gold_completeness",
            "findings",
            "alternative_screenings",
        ],
        "additionalProperties": False,
    }


def is_loopback_ollama(endpoint: str) -> bool:
    """Classify the same URL that the HTTP client uses, without resolving DNS."""
    try:
        url = httpx.URL(endpoint)
        if url.scheme not in {"http", "https"} or url.userinfo:
            return False
        return url.host == "localhost" or ip_address(url.host).is_loopback
    except (ValueError, httpx.InvalidURL):
        return False


class ProposalProviderError(RuntimeError):
    """Safe upstream diagnostics, with no request body, URL or credentials."""

    def __init__(self, message: str, code: str = "provider_unavailable", *, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def allows_local_fallback(self) -> bool:
        if self.status is not None:
            return self.status == 429 or 500 <= self.status < 600
        return self.code in {"provider_unavailable", "provider_timeout", "provider_invalid_response"}

    def diagnostics(self) -> dict[str, Any]:
        return {"failure_code": self.code, "http_status": self.status}


class StructuredProposalProvider(Protocol):
    provider_id: str
    model: str
    endpoint: str
    timeout_seconds: float | None

    def propose(self, *, task: str, source: list[dict[str, Any]], prompt: str, seed: int) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class LocalOllamaProvider:
    """Local-only Ollama structured output provider.

    The service endpoint and model are server configuration.  There is no UI
    field for a token because local Ollama does not need one.
    """

    endpoint: str = os.environ.get("RAG_EVAL_AUTHORING_OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
    model: str = os.environ.get("RAG_EVAL_AUTHORING_OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    provider_id: str = "ollama-local"
    # Every authoring model request is bounded. Durable jobs may choose a
    # larger persisted timeout, but never disable it entirely.
    timeout_seconds: float | None = 60.0

    def propose(self, *, task: str, source: list[dict[str, Any]], prompt: str, seed: int) -> dict[str, Any]:
        if not is_loopback_ollama(self.endpoint):
            raise ProposalProviderError("local Ollama requires a loopback endpoint", "provider_configuration")
        payload = {
            "model": self.model,
            "stream": False,
            "format": (
                _candidate_quality_format(source)
                if task == "candidate_quality_assessment"
                else "json"
            ),
            "options": {"seed": seed, "temperature": 0},
            "prompt": prompt + "\n\nSOURCE JSON:\n" + json.dumps(source, ensure_ascii=False, sort_keys=True),
        }
        body = _post_proposal(self.endpoint, None, self.timeout_seconds, payload)
        try:
            value = json.loads(body["response"])
        except (KeyError, TypeError, ValueError):
            raise ProposalProviderError("invalid Ollama proposal", "provider_invalid_response") from None
        if not isinstance(value, dict):
            raise ProposalProviderError("Ollama response must be a JSON object", "provider_invalid_response")
        return value


@dataclass(frozen=True, slots=True)
class OpenAIProposalProvider:
    """Use the chat-completions contract, never the custom proposal gateway."""

    endpoint: str
    model: str
    provider_id: str
    authorization: str | None = field(default=None, repr=False)
    timeout_seconds: float = 60.0

    def propose(self, *, task: str, source: list[dict[str, Any]], prompt: str, seed: int) -> dict[str, Any]:
        body = _post_proposal(
            self.endpoint,
            self.authorization,
            self.timeout_seconds,
            {
                "model": self.model,
                "stream": False,
                "seed": seed,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [{
                    "role": "user",
                    "content": prompt + "\n\nSOURCE JSON:\n" + json.dumps(source, ensure_ascii=False, sort_keys=True),
                }],
            },
        )
        try:
            result = body["choices"][0]
            if result.get("finish_reason") not in {None, "stop"}:
                raise ValueError("incomplete proposal")
            proposal = json.loads(result["message"]["content"])
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            raise ProposalProviderError("invalid remote chat completion", "provider_invalid_response") from None
        if not isinstance(proposal, dict):
            raise ProposalProviderError("remote proposal must be a JSON object", "provider_invalid_response")
        return proposal


def _post_proposal(
    endpoint: str, authorization: str | None, timeout: float | None, payload: dict[str, Any]
) -> dict[str, Any]:
    headers = {"Authorization": authorization} if authorization else {}
    try:
        response = httpx.post(
            endpoint, json=payload, headers=headers, timeout=timeout,
            trust_env=False, follow_redirects=False,
        )
        response.raise_for_status()
        value = response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        code = "provider_authentication" if status in {401, 403} else "provider_http_error"
        raise ProposalProviderError(f"proposal provider returned HTTP {status}", code, status=status) from None
    except httpx.TimeoutException:
        raise ProposalProviderError("proposal provider timed out", "provider_timeout") from None
    except httpx.HTTPError:
        raise ProposalProviderError("proposal provider unavailable") from None
    except ValueError:
        raise ProposalProviderError("invalid proposal response", "provider_invalid_response") from None
    if not isinstance(value, dict):
        raise ProposalProviderError("proposal response must be a JSON object", "provider_invalid_response")
    return value


@dataclass(frozen=True, slots=True)
class ConfiguredRemoteProvider:
    """Server-configured advanced provider; browser-held secrets are impossible here."""

    endpoint: str
    model: str
    authorization: str | None = field(default=None, repr=False)
    provider_id: str = "remote-configured"
    timeout_seconds: float = 60.0

    @classmethod
    def from_environment(cls, *, timeout_seconds: float) -> ConfiguredRemoteProvider:
        endpoint = os.environ.get("RAG_EVAL_AUTHORING_REMOTE_URL", "")
        model = os.environ.get("RAG_EVAL_AUTHORING_REMOTE_MODEL", "")
        if not endpoint or not model:
            raise ProposalProviderError("remote authoring provider is not server-configured", "provider_configuration")
        return cls(
            endpoint=endpoint, model=model, timeout_seconds=timeout_seconds,
            authorization=os.environ.get("RAG_EVAL_AUTHORING_REMOTE_AUTH"),
        )

    def propose(self, *, task: str, source: list[dict[str, Any]], prompt: str, seed: int) -> dict[str, Any]:
        payload = {"task": task, "model": self.model, "seed": seed, "prompt": prompt, "source": source}
        return _post_proposal(self.endpoint, self.authorization, self.timeout_seconds, payload)


def provider_metadata(provider: StructuredProposalProvider, *, prompt: str, seed: int) -> dict[str, Any]:
    metadata = {
        "provider": provider.provider_id,
        "model": provider.model,
        "prompt_digest": sha256(prompt.encode("utf-8")).hexdigest(),
        "seed": seed,
    }
    # Pin the resolved model route without recording its address or credentials.
    configuration = {
        **metadata,
        "endpoint": provider.endpoint,
        "timeout_seconds": provider.timeout_seconds,
    }
    return {**metadata, "configuration_digest": canonical_digest(configuration)}
