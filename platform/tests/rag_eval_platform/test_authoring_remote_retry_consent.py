from pathlib import Path

import pytest

from rag_eval.authoring.models import DiscoveryMethod
from rag_eval.authoring.workflow import AuthoringWorkflowError
from tests.rag_eval_platform.test_authoring_quality_gate import _resolved_candidate


def test_every_remote_job_retry_requires_fresh_explicit_consent(
    tmp_path: Path,
) -> None:
    authoring, dataset, target, candidate = _resolved_candidate(tmp_path)
    current = authoring.get(dataset.authoring_dataset_id)

    discovery = authoring.workflow.create_discovery_job(
        current,
        provider=DiscoveryMethod.REMOTE,
        remote_consent=True,
    )
    authoring.workflow.cancel_discovery_job(current, job_id=discovery.job_id)
    with pytest.raises(AuthoringWorkflowError, match="fresh explicit consent"):
        authoring.workflow.retry_discovery_job(current, job_id=discovery.job_id)
    retried_discovery = authoring.workflow.retry_discovery_job(
        current,
        job_id=discovery.job_id,
        remote_consent=True,
    )
    assert retried_discovery.remote_consent is True

    generation = authoring.workflow.create_generation_job(
        current,
        target_ids=[target.target_id],
        provider=DiscoveryMethod.REMOTE,
        remote_consent=True,
    )
    authoring.workflow.cancel_generation_job(current, job_id=generation.job_id)
    with pytest.raises(AuthoringWorkflowError, match="fresh explicit consent"):
        authoring.workflow.retry_generation_job(current, job_id=generation.job_id)
    retried_generation = authoring.workflow.retry_generation_job(
        current,
        job_id=generation.job_id,
        remote_consent=True,
    )
    assert retried_generation.remote_consent is True

    quality = authoring.workflow.create_quality_assessment_job(
        current,
        candidate_ids=[candidate.candidate_id],
        provider=DiscoveryMethod.REMOTE,
        remote_consent=True,
    )
    authoring.workflow.cancel_quality_assessment_job(current, job_id=quality.job_id)
    with pytest.raises(AuthoringWorkflowError, match="fresh explicit consent"):
        authoring.workflow.retry_quality_assessment_job(
            current,
            job_id=quality.job_id,
        )
    retried_quality = authoring.workflow.retry_quality_assessment_job(
        current,
        job_id=quality.job_id,
        remote_consent=True,
    )
    assert retried_quality.remote_consent is True
