"""OpenAI loopback transport for a run-scoped, managed LightRAG subprocess.

The native server has one static model endpoint for its lifetime. The Worker
serializes native operations and keeps the control-plane credentials in the
request context. Nested extraction and embedding requests may run in parallel.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import os
import secrets
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field, model_validator
from rag_eval.contracts.research import ModelArtifactIdentity
from rag_eval.managed.gateway import (
    GatewayFailure,
    gateway_call,
    require_gateway_permit,
)
from rag_eval.runs.plans import digest_json

if TYPE_CHECKING:
    from rag_eval_lightrag_adapter.adapter import LightRAGAdapterConfig


_CHAT = "/v1/chat/completions"
_EMBED = "/v1/embeddings"
_ROLES = ("extract", "keyword", "query", "vlm")
# Match the native OpenAI binding. Reject a malformed batch before LightRAG
# can retry it under a new logical call ID.
_EMBEDDING_DIM = 1536


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    model: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    artifact: ModelArtifactIdentity

    @model_validator(mode="after")
    def verified(self):
        if (
            not self.artifact.verified
            or self.model != self.artifact.requested_ref
            or self.revision != self.artifact.identity
        ):
            raise ValueError("model binding differs from frozen artifact")
        return self


@dataclass
class _Operation:
    context: Context | None
    failure: GatewayFailure | None = None
    pending: int = 0
    routes: set[str] = field(default_factory=set)
    answered: bool = False


class NativeGateway:
    def __init__(self) -> None:
        try:
            raw = json.loads(os.environ["RAG_EVAL_MANAGED_MODELS"])
            if not isinstance(raw, dict) or raw.keys() != {"llm", "embedding"}:
                raise ValueError
            self.bindings = {
                key: Binding.model_validate(value) for key, value in raw.items()
            }
        except (ValueError, KeyError, TypeError):
            raise ValueError("verified native model bindings required") from None
        self.details = {
            "model_transport": "gateway",
            "managed_models_digest": digest_json(raw),
        }
        self.server_key = secrets.token_urlsafe(32)
        self._local_key = secrets.token_urlsafe(32)
        self._query_key = secrets.token_urlsafe(32)
        self._generation: dict[str, float | int] = {}
        self._runner: web.AppRunner | None = None
        self._lock = asyncio.Lock()
        self._active: _Operation | None = None
        self._stopped = False
        self.endpoint = ""

    def validate_config(self, config: LightRAGAdapterConfig) -> None:
        if config.connection_mode != "managed_worker" or config.enable_rerank:
            raise ValueError("unsupported managed LightRAG transport")
        for role in ("llm", "query_llm", "embedding"):
            model = self.bindings["embedding" if role == "embedding" else "llm"]
            if (
                getattr(config.model, role + "_host") is not None
                or getattr(config.model, role + "_binding") != "openai"
                or getattr(config.model, role + "_model") != model.model
            ):
                raise ValueError("LightRAG role differs from the managed plan")

    def configure(self, env: dict[str, str], config: LightRAGAdapterConfig) -> None:
        self.validate_config(config)
        if not self.endpoint:
            raise RuntimeError("native gateway not started")
        for key in tuple(env):
            if key.upper().endswith(("_PROXY", "_API_KEY", "_HOST")):
                del env[key]
        env.update(
            LIGHTRAG_API_KEY=self.server_key,
            EMBEDDING_DIM=str(_EMBEDDING_DIM),
            EMBEDDING_USE_BASE64="false",
            RERANK_BINDING="null",
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        )
        for prefix in ("LLM", "EMBEDDING", *(role.upper() + "_LLM" for role in _ROLES)):
            name = "embedding" if prefix == "EMBEDDING" else "llm"
            env[prefix + "_MODEL"] = self.bindings[name].model
            env[prefix + "_BINDING"] = "openai"
            env[prefix + "_BINDING_HOST"] = self.endpoint
            env[prefix + "_BINDING_API_KEY"] = self._local_key
        # Some target versions ignore OpenAI seed options in their environment.
        # Identify the answering role independently of prompt text and pin its
        # registered settings at the actual dispatch boundary.
        env["QUERY_LLM_BINDING_API_KEY"] = self._query_key
        self._generation = config.generation.model_dump(
            include={"temperature", "seed"}, exclude_none=True
        )

    def verify_runtime(self, observed: dict) -> dict[str, str]:
        runtime = {}
        for name, binding in self.bindings.items():
            if (
                observed.get(name + "_binding") != "openai"
                or observed.get(name + "_binding_host") != self.endpoint
                or observed.get(name + "_model") != binding.model
            ):
                raise RuntimeError("unverified native model endpoint")
            runtime[name + "_binding"] = "openai"
            runtime[name + "_model"] = binding.model
        roles = observed.get("role_llm_config")
        if not isinstance(roles, dict) or set(roles) != set(_ROLES):
            raise RuntimeError("unverified native model roles")
        for role in roles.values():
            if (
                not isinstance(role, dict)
                or role.get("binding") != "openai"
                or role.get("host") != self.endpoint
                or role.get("model") != self.bindings["llm"].model
                or role.get("is_cross_provider") is not False
            ):
                raise RuntimeError("unverified native role endpoint")
        return runtime | {
            "query_llm_binding": "openai",
            "query_llm_model": self.bindings["llm"].model,
        }

    async def start(self) -> None:
        if self._runner or self._stopped:
            raise RuntimeError("native model listener is single-use")
        app = web.Application(client_max_size=4 * 1024 * 1024)
        for path in (_CHAT, _EMBED):
            app.router.add_post(path, self._forward)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
        await self._runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            await web.SockSite(self._runner, sock).start()
            self.endpoint = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        except BaseException:
            sock.close()
            await self.close()
            raise

    async def close(self) -> None:
        self._stopped = True
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    @asynccontextmanager
    async def operation(
        self,
        *,
        mount: bool = False,
        require_chat: bool = False,
        require_answer: bool = False,
    ) -> AsyncIterator[None]:
        if not mount:
            require_gateway_permit()
        async with self._lock:
            if self._stopped:
                raise GatewayFailure(indeterminate=True)
            op = _Operation(None if mount else copy_context())
            self._active = op
            try:
                yield
                if op.failure:
                    raise op.failure
                if (
                    op.pending
                    or (not mount and _EMBED not in op.routes)
                    or (require_chat and _CHAT not in op.routes)
                    or (require_answer and not op.answered)
                ):
                    raise GatewayFailure(indeterminate=True)
            except BaseException as exc:
                # Never lend a later operation's authority to a failed native
                # request that might still be executing in the background.
                self._stopped = True
                if op.failure and isinstance(exc, Exception) and exc is not op.failure:
                    raise op.failure from None
                raise
            finally:
                self._active = None

    async def _forward(self, request: web.Request) -> web.Response:
        # Only the child knows this random local key. Neither its headers nor
        # its choice of upstream are ever forwarded to the control plane.
        auth = request.headers.get("Authorization", "").encode()
        answering = hmac.compare_digest(auth, ("Bearer " + self._query_key).encode())
        if not answering and not hmac.compare_digest(
            auth, ("Bearer " + self._local_key).encode()
        ):
            raise web.HTTPForbidden()
        op = self._active
        if op is None or self._stopped or op.failure:
            raise web.HTTPForbidden()
        op.pending += 1
        try:
            if (
                op.context is None
                or request.headers.get("X-Stainless-Retry-Count", "0") != "0"
            ):
                raise GatewayFailure(indeterminate=True)
            body = await request.json()
            route = request.path
            binding = self.bindings["llm" if route == _CHAT else "embedding"]
            if (
                not isinstance(body, dict)
                or (answering and route != _CHAT)
                or body.get("model") != binding.model
                or body.get("stream", False) is not False
                or request.query_string
                or op is not self._active
                or op.failure
                or self._stopped
            ):
                raise GatewayFailure(indeterminate=False)
            if answering:
                body.update(self._generation)
            # aiohttp handlers are separate tasks. Use the context of the
            # current Worker RPC, never the one that started the listener.
            data = await asyncio.create_task(
                gateway_call(route, body, provider=binding.provider),
                context=op.context.copy(),
            )
            _validate_response(route, body, data, binding)
            op.routes.add(route)
            op.answered |= answering
            return web.json_response(data)
        except GatewayFailure as exc:
            if op.failure is None or exc.code == "gateway_indeterminate":
                op.failure = exc
        except Exception:  # noqa: BLE001
            # Fail closed even if a client or JSON decoder raises unexpectedly.
            # Never echo the upstream exception or request body to the child.
            op.failure = GatewayFailure(indeterminate=True)
        finally:
            op.pending -= 1
        # Suppress SDK and native retries. Java exclusively owns retries, and
        # a swallowed keyword/extraction failure still invalidates this RPC.
        return web.json_response(
            {"error": {"message": "managed model request failed"}},
            status=400,
            headers={"x-should-retry": "false"},
        )


def _validate_response(
    route: str, payload: dict, result: dict[str, Any], binding: Binding
) -> None:
    if (
        result.get("model") not in (binding.model, binding.revision)
        or result.get("model_revision", binding.revision) != binding.revision
    ):
        raise GatewayFailure(indeterminate=True)
    if route == _CHAT:
        choices = result.get("choices")
        if (
            not isinstance(choices, list)
            or not choices
            or not isinstance(choices[0], dict)
            or not isinstance(message := choices[0].get("message"), dict)
            or not isinstance(content := message.get("content"), str)
            or not content.strip()
        ):
            raise GatewayFailure(indeterminate=True)
    else:
        rows = result.get("data")
        if (
            not isinstance(rows, list)
            or not rows
            or len(rows) != len(payload.get("input", []))
            or any(
                not isinstance(row, dict)
                or type(row.get("index")) is not int
                or row["index"] != index
                or not isinstance(row.get("embedding"), list)
                or len(row["embedding"]) != _EMBEDDING_DIM
                or any(
                    type(value) not in (int, float) or not math.isfinite(value)
                    for value in row["embedding"]
                )
                for index, row in enumerate(rows)
            )
        ):
            raise GatewayFailure(indeterminate=True)
