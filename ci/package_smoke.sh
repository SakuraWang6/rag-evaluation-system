#!/usr/bin/env bash
# Run from any directory with bash <repo>/ci/package_smoke.sh [new-output-directory].
# Without an output directory the distributions are temporary too.
set -euo pipefail
work=$(mktemp -d)
work=$(cd "$work" && pwd)
trap 'rm -rf -- "$work"' EXIT
dist=${1:-"$work/dist"}
mkdir -p "$(dirname "$dist")"
mkdir "$dist"
dist=$(cd "$dist" && pwd)
cd "$(dirname "${BASH_SOURCE[0]}")/.."
python=${PYTHON_BASELINE:-3.11.15}
unset PYTHONPATH RAG_EVAL_ADAPTER_MANIFEST_DIR RAG_EVAL_CONNECTION_MODE

# The lock constrains third-party versions. Only wheel metadata selects which
# dependencies enter each environment. Never install an editable workspace copy.
uv export --frozen --all-packages --no-dev --no-emit-workspace --quiet \
    --format requirements.txt --output-file "$work/constraints.txt"

for name in platform hybrid-rag closed-book lightrag rag-anything; do
    package=rag-eval-adapter-$name
    if [[ $name == platform ]]; then
        package=rag-eval-platform
    fi
    uv build --python "$python" --package "$package" --out-dir "$dist/$name"
    wheels=("$dist"/platform/*.whl)
    if [[ $name != platform ]]; then
        wheels+=("$dist/$name"/*.whl)
    fi

    uv venv "$work/$name" --python "$python"
    executable="$work/$name/bin/python"
    uv pip install --python "$executable" -c "$work/constraints.txt" "${wheels[@]}"
    uv pip check --python "$executable"
    "$executable" -I - "$name" <<'PY'
import sys
from importlib.util import find_spec
from pathlib import Path

import rag_eval
from rag_eval.adapters.profiles import SystemProfileRegistry
from rag_eval.worker.main import load_factory

name = sys.argv[1]
profiles = SystemProfileRegistry()
for profile in profiles.list():
    root = profile.adapter_factory.partition(":")[0].split(".")[0]
    assert (find_spec(root) is not None) == (profile.adapter_id == name), root
if name == "platform":
    assert profiles.list()
    resources = Path(rag_eval.__file__).parent / "resources"
    assert (resources / "benchmark-v0/BENCHMARK_PROTOCOL_V0.md").is_file()
else:
    profile = profiles.latest(name)
    worker = load_factory(profile.adapter_factory)()
    platform_only = {
        "rag_eval.runs.plans",
        "rag_eval.runs.index_snapshots",
        "rag_eval.evaluation.unified.scorer",
    }
    assert platform_only.isdisjoint(sys.modules), sorted(platform_only.intersection(sys.modules))
    assert worker.identity.system_id == name
    assert worker.identity.adapter_id == profile.adapter_id
    assert worker.identity.system_version not in ("", "unknown")
print(f"{name} wheel OK")
PY
    if [[ $name == platform ]]; then
        "$work/$name/bin/rag-eval" --help
    fi
done
