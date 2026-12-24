"""Structured proposal providers for Authoring; never browser-secret clients."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import ip_address
from typing import Any, Protocol

import httpx

from rag_eval.authoring.quality import REQUIRED_QUALITY_DIMENSIONS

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
    pass


class StructuredProposalProvider(Protocol):
    provider_id: str
    model: str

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
            raise ProposalProviderError("local Ollama requires a loopback endpoint")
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
        try:
            # Do not inherit desktop-shell proxy settings for a loopback-only
            # provider. They can make a local Ollama request hang even when
            # the model service is healthy.
            response = httpx.post(
                self.endpoint,
                json=payload,
                timeout=self.timeout_seconds,
                trust_env=False,
            )
            response.raise_for_status()
            body = response.json()
            value = json.loads(str(body["response"]))
        except (httpx.HTTPError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProposalProviderError(f"local Ollama proposal failed: {exc}") from exc
        if not isinstance(value, dict):
            raise ProposalProviderError("local Ollama response must be a JSON object")
        return value


@dataclass(frozen=True, slots=True)
class ConfiguredRemoteProvider:
    """Server-configured advanced provider; browser-held secrets are impossible here."""

    endpoint: str
    model: str
    authorization: str | None = None
    provider_id: str = "remote-configured"
    timeout_seconds: float = 60.0

    @classmethod
    def from_environment(cls) -> ConfiguredRemoteProvider:
        endpoint = os.environ.get("RAG_EVAL_AUTHORING_REMOTE_URL", "")
        model = os.environ.get("RAG_EVAL_AUTHORING_REMOTE_MODEL", "")
        if not endpoint or not model:
            raise ProposalProviderError("remote authoring provider is not server-configured")
        return cls(endpoint=endpoint, model=model, authorization=os.environ.get("RAG_EVAL_AUTHORING_REMOTE_AUTH"))

    def propose(self, *, task: str, source: list[dict[str, Any]], prompt: str, seed: int) -> dict[str, Any]:
        headers = {"Authorization": self.authorization} if self.authorization else {}
        payload = {"task": task, "model": self.model, "seed": seed, "prompt": prompt, "source": source}
        try:
            response = httpx.post(
                self.endpoint,
                json=payload,
                headers=headers,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            value = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProposalProviderError(f"configured remote proposal failed: {exc}") from exc
        if not isinstance(value, dict):
            raise ProposalProviderError("configured remote response must be a JSON object")
        return value


def provider_metadata(provider: StructuredProposalProvider, *, prompt: str, seed: int) -> dict[str, Any]:
    return {
        "provider": provider.provider_id,
        "model": provider.model,
        "prompt_digest": sha256(prompt.encode("utf-8")).hexdigest(),
        "seed": seed,
    }
