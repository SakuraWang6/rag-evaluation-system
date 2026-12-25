"""A local Worker and a synthetic upstream exercise the sealed A/B protocol."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

from rag_eval.contracts.wire import WorkerIdentityV2
from rag_eval.datasets.curation import curation_store
from rag_eval.evaluation.unified.scorer import scorer_source_digest
from rag_eval.managed.bindings import PlanRequest
from rag_eval.managed.deployment import Configuration, provision
from rag_eval.managed.planning import create_plans
from rag_eval.storage.atomic import atomic_write_json
from tests.rag_eval_platform.test_managed_planning import config
from tests.rag_eval_platform.test_suites import _import, _paper, _request


def _probe_worker(executable: str):
    cache = Path(os.environ["TIKTOKEN_CACHE_DIR"])
    assert Path(executable).is_absolute() and cache.is_absolute() and cache.is_dir()
    output = subprocess.check_output(
        [
            executable,
            "-I",
            "-c",
            """
import json
from rag_eval_lightrag_adapter.adapter import create_worker_definition, package_source_digest
print(json.dumps([create_worker_definition().identity.model_dump(), package_source_digest("lightrag")]))
""",
        ],
        env={"PATH": os.environ["PATH"], "TIKTOKEN_CACHE_DIR": str(cache)},
        timeout=30,
        text=True,
    )
    identity, digest = json.loads(output)
    return WorkerIdentityV2.model_validate(identity), digest


def paper_input():
    paper = _paper("native", "Water filtration in Reedbank Basin.", title="Field study")
    paper["full_text"] = [
        {
            "section_name": "Study site",
            "paragraphs": [
                (
                    "Reedbank Basin is a wetland. The North River flows into Reedbank Basin. "
                    "Researchers studied water filtration in Reedbank Basin."
                )
            ],
        }
    ]
    return paper


def _variant(home: Path) -> Path:
    """Build a local synthetic second implementation, without changing the installation."""
    from rag_eval_hybrid_rag_adapter import retrieval

    root = home / "versions" / "candidate"
    venv.EnvBuilder(symlinks=True).create(root)
    packages = next(root.glob("lib/python*/site-packages"))
    # Make the already installed dependencies available offline. The copy of the
    # Worker lives inside this temporary interpreter and takes precedence.
    paths = [
        p for p in sys.path if p and p.endswith(("/site-packages", "/platform/src"))
    ]
    (packages / "fixture.pth").write_text("\n".join(paths) + "\n")
    original = Path(retrieval.__file__).parent
    copy = shutil.copytree(
        original, packages / original.name, ignore=shutil.ignore_patterns("__pycache__")
    )
    source = copy / "retrieval.py"
    code = source.read_text()
    # Compare two implementations of the same token filter. BM25 weights,
    # tokenization and ordered accumulation stay fixed in hybrid-version/1.
    before = "sorted(set(terms(question)).intersection(self.idf))"
    after = "sorted(t for t in set(terms(question)) if t in self.idf)"
    assert code.count(before) == 1
    source.write_text(code.replace(before, after))
    return root / "bin" / "python"


def prepare_versions(service, home: Path) -> None:
    """Measure and freeze both builds with the same planner used in the CLI."""
    store = curation_store(service)
    (suite,) = store.freeze(_request(_import(store, paper_input()), "native-paper"))
    path = config(home, str(_variant(home)))
    deployed = provision(service, Configuration.model_validate_json(path.read_bytes()))
    batch = PlanRequest(
        suite_key=suite.suite_key,
        revision=suite.revision,
        manifest_digest=suite.manifest_digest,
        deployment_digest=deployed["deployment_digest"],
        scorer_digest=scorer_source_digest(),
        seed=17,
        repetitions=2,
    )
    atomic_write_json(home / "version-suite.json", create_plans(service, batch))
