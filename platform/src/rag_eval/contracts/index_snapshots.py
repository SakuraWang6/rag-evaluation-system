"""Shared key derivation and read-only file checks for prepared indexes."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from rag_eval.contracts.canonical import digest_json
from rag_eval.contracts.wire import WorkerIdentityV2

# Include unknown options by default. Adapters must additionally report the
# *effective* build identity (including environment defaults and model locks).
_QUERY_ONLY = frozenset(
    {
        "query_mode",
        "context_policy",
        "protected_text_tokens",
        "max_context_tokens",
        "max_entity_tokens",
        "max_relation_tokens",
        "generation",
        "generation_prompt",
        "generation_options",
        "retrieval_candidate_k",
        "final_context_k",
        "enable_rerank",
        "rerank_model",
        "ranking_strategy",
        "query_timeout_seconds",
    }
)


def requested_build_inputs(config: dict[str, Any]) -> dict[str, Any]:
    inputs = {key: value for key, value in config.items() if key not in _QUERY_ONLY}
    if isinstance(inputs.get("model"), dict):
        inputs["model"] = {
            key: value
            for key, value in inputs["model"].items()
            if not key.startswith("query_")
        }
        if not inputs["model"]:
            del inputs["model"]
    return inputs


def index_build_config_digest(
    *,
    source_sha256: str,
    identity: WorkerIdentityV2,
    seed: int,
    adapter_config: dict[str, Any],
    build_inputs: dict[str, Any],
) -> str:
    """Bind requested and measured build inputs, including the round seed."""

    if not build_inputs:
        raise ValueError("snapshot requires measured index build inputs")
    return digest_json(
        {
            "source_sha256": source_sha256,
            "worker": identity.model_dump(mode="json"),
            "seed": seed,
            "requested": requested_build_inputs(adapter_config),
            "measured": build_inputs,
        }
    )


def index_files(root: Path, *, reject_cache: bool = False) -> list[Path]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("index storage is absent or a symbolic link")
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("index snapshots require ordinary files and directories")
        relative = path.relative_to(root)
        if any("cache" in part.casefold() for part in relative.parts):
            if reject_cache:
                raise ValueError("a staged index must not contain cache files")
            continue
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise ValueError("index snapshot contains a hard link")
            files.append(relative)
    if not files:
        raise ValueError("cannot snapshot an empty index")
    return files


def index_artifact_digest(root: Path, *, reject_cache: bool = False) -> str:
    """Digest an ordered manifest of relative paths and exact file bytes."""

    manifest = []
    for relative in index_files(root, reject_cache=reject_cache):
        with (root / relative).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest.append((relative.as_posix(), digest))
    return digest_json(manifest)


def verify_index(
    root: Path, expected: str | None, *, reject_cache: bool = False
) -> None:
    if index_artifact_digest(root, reject_cache=reject_cache) != expected:
        raise ValueError("index_artifact_digest differs from the pinned build")
