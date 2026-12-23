"""Dev evidence may suggest review pairs. It never certifies a document family."""

import json
import runpy
import stat
from copy import deepcopy
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "inspect_public_dev.py"
preview = runpy.run_path(str(SCRIPT))


def inputs():
    questions = [
        {
            "uid": str(i),
            "order": i,
            "question": f"Where is source {i}?",
            "answer": ["example"],
            "answer_type": "span",
            "scale": "",
            "derivation": "",
        }
        for i in range(6)
    ]
    return (
        {"table": {"uid": "T"}, "questions": questions},
        {
            "doc": {"uid": "D", "source": "example.pdf", "page": 4},
            "questions": [
                dict(q, uid="other" + q["uid"], order=8) for q in reversed(questions)
            ],
        },
    )


def test_private_review_links_do_not_assign_report_ids(tmp_path):
    source, page = inputs()
    before = deepcopy(source)
    output = tmp_path / "review.json"
    summary = preview["crosswalk"]([source], [page], output)
    assert summary["unique_full_matches"] == 1
    assert summary["confirmed_by_custodian"] == 0
    assert source == before
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    [link] = json.loads(output.read_bytes())["links"]
    assert link == {
        "table_uid": "T",
        "status": "candidate",
        "reference_doc": "D",
        "source_file": "example.pdf",
        "page": 4,
    }
    with pytest.raises(FileExistsError):
        preview["crosswalk"]([source], [page], output)


def test_partial_and_non_unique_matches_cannot_produce_suggestions():
    source, page = inputs()
    candidates = preview["candidates"]
    for left, right in (([source, source], [page]), ([source], [page, page])):
        assert all(r["status"] == "unresolved" for r in candidates(left, right))
    for name in ("question", "answer", "answer_type", "scale", "derivation"):
        edited = deepcopy(page)
        edited["questions"][1][name] = "changed"
        assert candidates([source], [edited]) == [
            {"table_uid": "T", "status": "unresolved"}
        ]
    page["questions"].pop()
    source["questions"].pop(0)
    assert candidates([source], [page])[0]["status"] == "unresolved"


def test_preview_checks_archive_pin_before_reading_members(tmp_path):
    (tmp_path / "qasper-train-dev-v0.3.tgz").write_bytes(b"changed archive")
    with pytest.raises(ValueError, match="development source mismatch"):
        preview["read_sources"](tmp_path)
