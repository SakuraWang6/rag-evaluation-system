"""Shared model transport for managed Workers. Credentials stay in launch state."""

from __future__ import annotations

import os
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field

from rag_eval.contracts.observation import ContentObservation
from rag_eval.managed.gateway import managed_call
from rag_eval.managed.model_routes import dispatch

GenerationBinding = Literal["ollama", "openai", "deterministic"]
BASELINE_INSTRUCTIONS = {
    "closed-book": (
        "Answer the question directly and concisely using your own knowledge. "
        "If you do not know the answer, say so."
    ),
    "hybrid-rag": (
        "Answer the question concisely using only the context. "
        "If the evidence is insufficient, say so. Preserve units."
    ),
}


class GenerationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    llm_binding: GenerationBinding = "ollama"
    llm_model: str = Field(default="qwen3:4b-instruct", min_length=1)
    query_llm_binding: GenerationBinding | None = None
    query_llm_model: str | None = Field(default=None, min_length=1)

    @property
    def query_target(self) -> tuple[GenerationBinding, str]:
        """Resolve the query overrides for both dispatch and strict comparison."""
        return (
            self.query_llm_binding or self.llm_binding,
            self.query_llm_model or self.llm_model,
        )


class GenerationOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    temperature: float = Field(default=0.0, ge=0, le=2)
    max_tokens: int = Field(default=512, ge=1)
    top_p: float | None = Field(default=None, gt=0, le=1)
    seed: int | None = None
    user_prompt: str | None = Field(default=None, min_length=1)

    def for_query(self, adapter: str, overrides: dict[str, Any]) -> GenerationOptions:
        """Resolve prompt and sampling defaults exactly as sent to the model."""
        options = GenerationOptions.model_validate({**self.model_dump(), **overrides})
        if options.user_prompt is None:
            return options.model_copy(
                update={"user_prompt": BASELINE_INSTRUCTIONS[adapter]}
            )
        return options


def model_endpoint(host: str, route: str) -> str:
    """Accept a service root, versioned gateway base, or full operation URL."""
    base = host.rstrip("/")
    parts = urlsplit(base)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("invalid model service endpoint")
    for suffix in (
        "/chat/completions",
        "/completions",
        "/embeddings",
        "/rerank",
        "/models",
        "/api/generate",
        "/api/chat",
        "/api/embed",
        "/api/tags",
        "/api/version",
    ):
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            break
    if not route.startswith("/api/") and not urlsplit(base).path:
        base += "/v1"
    return base + route


async def post_model(
    host: str, route: str, payload: dict[str, Any], api_key: str | None
) -> dict[str, Any]:
    """Make one request. Keep URLs, secrets and upstream bodies out of Wire errors."""
    if managed_call():
        return await dispatch("/v1" + route, payload)
    endpoint = model_endpoint(host, route)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
            response = await client.post(endpoint, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"{route} returned HTTP {exc.response.status_code}"
        ) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise RuntimeError(f"{route} failed ({type(exc).__name__})") from None
    if not isinstance(data, dict) or "error" in data:
        raise ValueError(f"invalid {route} response")
    return data


async def generate_answer(
    model: GenerationModel,
    prompt: str,
    options: GenerationOptions,
    *,
    offline_answer: str,
) -> ContentObservation:
    binding, name = model.query_target
    if binding == "deterministic":
        return ContentObservation.observed(offline_answer)
    host = os.getenv("QUERY_LLM_BINDING_HOST") or os.getenv("LLM_BINDING_HOST")
    key = os.getenv("QUERY_LLM_BINDING_API_KEY") or os.getenv("LLM_BINDING_API_KEY")
    params = options.model_dump(exclude={"user_prompt"}, exclude_none=True)
    if binding == "ollama":
        params["num_predict"] = params.pop("max_tokens")
        data = await post_model(
            host or os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434"),
            "/api/generate",
            {"model": name, "prompt": prompt, "stream": False, "options": params},
            key,
        )
        answer = data.get("response")
        stop_reason = data.get("done_reason")
        if stop_reason == "stop" and "done" in data and data["done"] is not True:
            stop_reason = None
    else:
        data = await post_model(
            host or "",
            "/chat/completions",
            {
                "model": name,
                "messages": [{"role": "user", "content": prompt}],
                **params,
            },
            key,
        )
        try:
            choice = data["choices"][0]
            answer = choice["message"]["content"]
            stop_reason = choice.get("finish_reason")
        except (IndexError, KeyError, TypeError):
            raise ValueError("invalid chat completion response") from None
    if not isinstance(answer, str) or not answer.strip():
        raise ValueError("generator did not return a non-empty answer")
    return ContentObservation.generated(answer, stop_reason=stop_reason)
