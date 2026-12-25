"""Review consent depends on the actual transport at the time of dispatch."""

import json
from unittest.mock import patch

import httpx
import pytest

from rag_eval.authoring.providers import (
    LocalOllamaProvider,
    ProposalProviderError,
)
from rag_eval.llm import LLMProviderKind, LLMStage, provider_api_view
from tests.rag_eval_platform import test_review_eligibility as fx
from tests.rag_eval_platform.test_semantic_batches import (
    CORRECTNESS,
    SUPPORT,
    _join,
    _proposal,
    _publish,
)

REMOTE = "https://remote.example.invalid"
AXES = [
    (CORRECTNESS, "/semantic-review", "semantic_review_coordinator"),
    (SUPPORT, "/semantic-answer-support-review", "semantic_support_review_coordinator"),
]


@pytest.mark.parametrize(("route", "single", "coord"), AXES)
def test_nonlocal_ollama_is_never_a_local_review_binding(
    tmp_path, monkeypatch, route, single, coord
):
    monkeypatch.setenv("RAG_EVAL_AUTHORING_OLLAMA_URL", REMOTE)
    service, client = _publish(tmp_path, monkeypatch)
    reviewer = getattr(service, coord).reviewer
    with patch.object(LocalOllamaProvider, "propose") as propose:
        assert not reviewer.automatically_available()[0]
        result = client.post(route)
        assert result.status_code == 200 and result.json()["state"] == "not_configured"
        for consent in (False, True):
            response = client.post(fx.CASE + single, json={"remote_consent": consent})
            assert response.status_code == 422
        propose.assert_not_called()
    config = client.get("/api/v1/product/llm/config").raise_for_status().json()
    assert config["providers"][0]["review_transport"] == "unavailable"


@pytest.mark.parametrize(("route", "single", "coord"), AXES)
def test_queued_review_rechecks_the_actual_endpoint(
    tmp_path, monkeypatch, route, single, coord
):
    service, client = _publish(tmp_path, monkeypatch)
    controller = getattr(service, coord)
    llm = controller.reviewer.llm
    local, binding = llm.provider_for_stage(LLMStage.REVIEW_ASSIST)
    remote = local.model_copy(update={"endpoint": REMOTE})
    with (
        patch.object(
            llm, "provider_for_stage", side_effect=[(local, binding), (remote, binding)]
        ),
        patch.object(LocalOllamaProvider, "propose") as propose,
    ):
        assert client.post(route).status_code == 202
        _join(controller)
        assert (
            controller.reviewer.store.review_run_status(fx.RUN).state
            == "completed_with_errors"
        )
        propose.assert_not_called()


@pytest.mark.parametrize(("route", "single", "coord"), AXES)
def test_remote_single_case_requires_an_explicit_boolean(
    tmp_path, monkeypatch, route, single, coord
):
    service, client = _publish(tmp_path, monkeypatch)
    llm = getattr(service, coord).reviewer.llm
    local, binding = llm.provider_for_stage(LLMStage.REVIEW_ASSIST)
    remote = local.model_copy(
        update={"kind": LLMProviderKind.OPENAI_COMPATIBLE, "endpoint": REMOTE}
    )
    assert provider_api_view(remote)["review_transport"] == "remote"
    current = llm.current()
    llm.save(
        [remote], current.bindings, actor="test", reason="explicit remote review"
    )
    task = "semantic_answer_adjudication" if route == CORRECTNESS else "answer_support"
    response = httpx.Response(
        200,
        request=httpx.Request("POST", REMOTE),
        json={"choices": [{"message": {"content": json.dumps(_proposal(task))}}]},
    )
    with patch("httpx.post", return_value=response) as propose:
        assert client.post(route).json()["state"] == "not_configured"
        for consent in (False, 1, "yes", "true"):
            assert (
                client.post(
                    fx.CASE + single, json={"remote_consent": consent}
                ).status_code
                == 422
            )
        propose.assert_not_called()
        client.post(fx.CASE + single, json={"remote_consent": True}).raise_for_status()
        propose.assert_called_once()
        assert propose.call_args.args == (f"{REMOTE}/chat/completions",)
        assert propose.call_args.kwargs["json"]["model"] == binding.model
    keyed = remote.model_copy(update={"api_key_ref": "synthetic"})
    assert provider_api_view(keyed)["review_transport"] == "unavailable"


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.0.0.2", "[::1]"])
def test_review_transport_allows_local_addresses(tmp_path, monkeypatch, host):
    monkeypatch.setenv("RAG_EVAL_AUTHORING_OLLAMA_URL", f"http://{host}:11434")
    service, client = _publish(tmp_path, monkeypatch)
    local = (
        client.get("/api/v1/product/llm/config")
        .raise_for_status()
        .json()["providers"][0]
    )
    assert local["review_transport"] == "local"
    assert service.semantic_review_coordinator.reviewer.automatically_available()[0]


@pytest.mark.parametrize(
    "endpoint", [REMOTE, "http://localhost.example.invalid", "http://192.0.2.1"]
)
def test_local_proposal_provider_checks_environment_fallback_at_dispatch(endpoint):
    with patch("httpx.post") as send:
        with pytest.raises(ProposalProviderError, match="loopback"):
            LocalOllamaProvider(endpoint=endpoint).propose(
                task="review", source=[], prompt="", seed=0
            )
        send.assert_not_called()
