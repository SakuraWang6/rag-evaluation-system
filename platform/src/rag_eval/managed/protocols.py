"""The bundled protocol registry is shared with the Java control plane."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

from rag_eval.contracts.canonical import digest_json

ORIGINAL = "native-context/1"
VERSION_TREATMENT = "system.system_config_digest"
_CATALOG = json.loads(files(__package__).joinpath("protocols.json").read_bytes())


@dataclass(frozen=True)
class StudyProtocol:
    pair: tuple[str, str]
    treatment: str
    share_index: bool
    roles: dict[str, dict[str, str]]

    def validate_codes(self, codes: set[str]) -> None:
        if not set(self.pair) <= codes <= self.roles.keys():
            raise ValueError("arm matrix differs from the study protocol")

    def check_role(self, code: str, expected: dict[str, Any]) -> None:
        role = self.roles[code]
        research = expected.get("research")
        if (
            not isinstance(research, dict)
            or type(research.get("synthetic")) is not bool
        ):
            raise ValueError("unverified Worker kind")
        if research["synthetic"]:
            # A pinned fake Worker only models the primary treatment.
            if code not in self.pair:
                return
        elif role["adapter"] != research.get("adapter_id"):
            raise ValueError("unverified adapter")
        if expected.get("query_mode") != role["mode"] or expected.get(
            "context_policy"
        ) != role.get("context"):
            raise ValueError("unverified treatment")


def protocol_by_version(version: str) -> StudyProtocol:
    definition = _CATALOG.get(version)
    if definition is None:
        raise ValueError("unknown study protocol")
    return protocol_for(
        {"protocol": definition, "paired_comparison": ":".join(definition["pair"])}
    )


def check_development_profile(adapter: str, mode: object, profile: object) -> None:
    """Development runs have no study arms, but still bind a metering profile."""
    if not any(
        (adapter, mode, profile) == (role["adapter"], role["mode"], role["metering"])
        for protocol in _CATALOG.values()
        for role in protocol["roles"].values()
    ):
        raise ValueError("wrong model profile")


def protocol_for(analysis: dict[str, Any]) -> StudyProtocol:
    raw = analysis.get("protocol")
    if (
        not isinstance(raw, dict)
        or not raw.get("version")
        or not isinstance(raw["version"], str)
    ):
        raise ValueError("invalid study protocol")
    definition = _CATALOG.get(raw["version"])
    if not definition or digest_json(definition) != digest_json(raw):
        raise ValueError("unknown or changed study protocol")
    if analysis.get("paired_comparison") != ":".join(definition["pair"]):
        raise ValueError("pair differs from the study protocol")
    return StudyProtocol(
        tuple(definition["pair"]),
        definition["treatment"],
        definition["share_index"],
        definition["roles"],
    )
