"""Inputs only. Never open a Platform store or synthesize plans or admissions."""

import hashlib
import json
import os
import sys
from pathlib import Path

from tests.rag_eval_platform.managed_lightrag_fixture import (
    _probe_worker,
    _variant,
    paper_input,
)
from tests.rag_eval_platform.test_curation_cli import _papers
from tests.rag_eval_platform.test_managed_planning import config, write_config


def native(path: Path):
    paper = json.dumps([paper_input()]).encode()
    (path / "source.json").write_bytes(paper)
    metadata = path / "metadata.json"
    details = json.loads(metadata.read_bytes())
    details["source_sha256"] = hashlib.sha256(paper).hexdigest()
    metadata.write_text(json.dumps(details))
    runtime = os.environ["RAG_EVAL_LIGHTRAG_WORKER_PYTHON"]
    _, target = _probe_worker(runtime)
    deployment = json.loads(config(path).read_bytes())
    deployment.update(
        protocol_version="native-context/1",
        workers={
            code: {
                "connection_id": f"installed-{code}",
                "python_executable": runtime if code in "AB" else sys.executable,
                **({"expected_target_source_digest": target} if code in "AB" else {}),
            }
            for code in "ABCD"
        },
    )
    write_config(path, deployment)


if __name__ == "__main__":
    path = Path(sys.argv[1])
    _papers(path)
    if len(sys.argv) == 3 and sys.argv[2] == "native":
        native(path)
    else:
        config(path)
        config(path, str(_variant(path)))
