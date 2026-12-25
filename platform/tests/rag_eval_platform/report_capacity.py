"""Loopback-only report fixture for the Java capacity integration test.

Replace only the artifact source and identity checks with a fixed synthetic
matrix. Keep the signed engine routes, one-use callback, inference, immutable
publication, read verification and serialization on the production path.
"""

import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn

from rag_eval.managed import reports
from rag_eval.managed.api import create_managed_app
from rag_eval.managed.inference import InferencePlan
from tests.rag_eval_platform.managed_fixture import fixture
from tests.rag_eval_platform.test_managed_inference import guarded_parameters
from tests.rag_eval_platform.test_managed_reports import DIGEST, _paired_study


def serve(home: Path, size: int, stride: int, resamples: int):
    secret = os.environ["RAG_EVAL_SERVICE_SECRET"]
    app = create_managed_app(fixture(home, managed_secret=secret))
    batch, rows = _paired_study(
        "AB",
        size=size,
        plan=guarded_parameters(resamples=resamples),
        counts=lambda i: (1, 1, 0, int(i % size % stride == 0)),
    )
    # Expose actual Python bounds to the Java test even on small, routine runs.
    limits = {
        "documents": reports.MAX_DOCUMENTS,
        "resamples": InferencePlan.model_json_schema()["properties"]["resamples"]["maximum"],
    }
    (home / "limits.json").write_text(json.dumps(limits))
    (home / "request.json").write_text(batch.model_dump_json())
    dispatch = SimpleNamespace(authorization=DIGEST)
    pins = {pin.run_id: pin for pin in batch.runs}

    def verified(_, request):
        assert request.study_id == batch.study_id and request.runs == batch.runs
        for row in rows:
            yield pins[row.run_id], row, dispatch, None

    with (
        patch.object(reports, "_verified_cases", verified),
        patch.object(reports, "_decision", lambda _, pin, row, *_args: row),
        patch.object(reports, "strict_pair", lambda *_args, **_kwargs: True),
        patch.object(reports.attribution, "observe", lambda row, _: row.observations),
        socket.socket() as server,
    ):
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        server.setblocking(False)
        (home / "port.tmp").write_text(str(port))
        (home / "port.tmp").rename(home / "port")
        config = uvicorn.Config(app, access_log=False)
        uvicorn.Server(config).run(sockets=[server])


if __name__ == "__main__":
    serve(Path(sys.argv[1]), *map(int, sys.argv[2:]))
