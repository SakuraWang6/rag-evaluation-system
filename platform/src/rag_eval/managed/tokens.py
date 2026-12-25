"""Authenticated internal handoff, independent of Worker and model credentials."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field

from fastapi import HTTPException

_METADATA = {
    "resolve",
    "resolve-batch",
    "resolve-suite",
    "freeze-report",
    "read-report",
}
_ENGINE = _METADATA | {"dispatch", "status", "publication-receipt", "stop", "review"}
_CALLBACKS = {"admit", "heartbeat", "attempts", "receipt", "publish", "artifact"}


@dataclass(frozen=True)
class Scope:
    job_id: str | None
    plan_digest: str
    lease_epoch: int
    trace_id: str | None = field(default=None, compare=False)


def _encode(value: bytes) -> bytes:
    return base64.urlsafe_b64encode(value).rstrip(b"=")


class ServiceTokens:
    def __init__(self, secret: str) -> None:
        if not secret.strip() or len(secret.encode()) < 32:
            raise ValueError("managed execution needs at least 32 secret bytes")
        self._key = secret.encode()

    def _signature(self, payload: bytes) -> bytes:
        return _encode(hmac.digest(self._key, payload, "sha256"))

    def verify(
        self,
        authorization: str | None,
        purpose: str,
        job_id: str | None,
        body: bytes = b"",
    ) -> Scope:
        if (
            not authorization
            or len(authorization) > 4096
            or not authorization.startswith("Bearer ")
        ):
            raise HTTPException(401, "INVALID_TOKEN")
        try:
            payload, signature = authorization[7:].encode("ascii").split(b".", 1)
            if not hmac.compare_digest(self._signature(payload), signature):
                raise HTTPException(401, "INVALID_TOKEN")
            claims = json.loads(base64.urlsafe_b64decode(payload + b"==="))
        except ValueError:
            raise HTTPException(401, "INVALID_TOKEN") from None
        if (
            not isinstance(claims, dict)
            or claims.get("iss") != "control-plane"
            or claims.get("aud") != "engine"
            or type(claims.get("exp")) is not int
            or claims["exp"] <= time.time()
        ):
            raise HTTPException(401, "INVALID_TOKEN")
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        plan = claims.get("plan_digest")
        epoch = claims.get("lease_epoch")
        if (
            purpose not in _ENGINE
            or claims.get("purpose") != purpose
            or claims.get("job_id") != job_id
            or claims.get("body_digest") != digest
            or not isinstance(plan, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", plan)
            or type(epoch) is not int
            or (
                purpose in _METADATA
                and (job_id is not None or epoch != 0 or plan != digest)
            )
            or (purpose not in _METADATA and (not job_id or epoch < 1))
        ):
            raise HTTPException(403, "INVALID_SCOPE")
        return Scope(job_id, plan, epoch)

    def headers(self, scope: Scope, purpose: str) -> dict[str, str]:
        if purpose not in _CALLBACKS or not scope.job_id or scope.lease_epoch < 1:
            raise ValueError("callback requires an active execution scope")
        claims = {
            "iss": "engine",
            "aud": "control-plane",
            "purpose": purpose,
            "job_id": scope.job_id,
            "plan_digest": scope.plan_digest,
            "lease_epoch": scope.lease_epoch,
            "exp": int(time.time()) + 60,
        }
        payload = _encode(json.dumps(claims, separators=(",", ":")).encode())
        headers = {
            "Authorization": f"Bearer {payload.decode()}.{self._signature(payload).decode()}"
        }
        if scope.trace_id:
            headers["X-Trace-Id"] = scope.trace_id
        return headers
