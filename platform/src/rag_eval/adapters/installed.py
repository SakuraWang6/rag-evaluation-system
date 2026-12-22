"""Worker package provenance from distribution metadata, independent of source trees."""

from __future__ import annotations

import json
import re
from importlib import metadata


def installed_identity(distribution: str) -> dict[str, str | None]:
    """Read a resolved Git commit only for VCS installs with PEP 610 metadata.

    A wheel, editable directory, or index install need not identify any commit.
    Never infer one from a containing repository or expose installation URLs.
    """
    try:
        package = metadata.distribution(distribution)
    except metadata.PackageNotFoundError:
        return {"package_version": None, "git_commit": None}
    identity: dict[str, str | None] = {"package_version": package.version, "git_commit": None}
    try:
        raw = package.read_text("direct_url.json")
        source = json.loads(raw) if raw else None
    except (OSError, ValueError):
        return identity
    if not isinstance(source, dict) or "dir_info" in source or "archive_info" in source:
        return identity
    vcs = source.get("vcs_info")
    if isinstance(vcs, dict) and vcs.get("vcs") == "git":
        commit = vcs.get("commit_id")
        if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", commit):
            identity["git_commit"] = commit
    return identity


def installed_version(distribution: str) -> str | None:
    """Include an available commit in the version carried by Wire and Artifact 2.0."""
    identity = installed_identity(distribution)
    version, revision = identity["package_version"], identity["git_commit"]
    if not version or not revision:
        return version
    separator = "." if "+" in version else "+"
    return f"{version}{separator}git.{revision}"
