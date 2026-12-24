"""Compare offline native table mapping across checkouts.

Run each size in a fresh interpreter. Point PYTHONPATH at the checkout's
platform/src and adapters/lightrag/src and use this same script in both runs.
Save the first JSON output, then pass it as --baseline to the second run.
"""

import argparse
import gc
import hashlib
import json
import resource
import sys
import tracemalloc
from pathlib import Path
from statistics import median
from time import perf_counter

from test_native_unified_trace import observe_sparse_tables, sparse_tables

SIZES = {"small": (1, 2, 4), "medium": (3, 6, 6), "large": (6, 10, 8)}


def proof_digest(snapshot):
    digest = hashlib.sha256()
    for group in (
        snapshot.provenance_edges,
        snapshot.canonical_mapping_records,
        snapshot.mapping_diagnostics,
        snapshot.validation_receipts,
    ):
        for record in group:
            digest.update(record.model_dump_json().encode())
            digest.update(b"\n")
    digest.update(
        json.dumps(snapshot.provenance_edge_ids_by_chunk, sort_keys=True).encode()
    )
    return digest.hexdigest()


def measure(size, repeats):
    document, chunks = sparse_tables(*SIZES[size])
    timings = []
    for _ in range(repeats):
        gc.collect()
        started = perf_counter()
        snapshot = observe_sparse_tables(document, chunks)
        timings.append(perf_counter() - started)
        del snapshot
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    gc.collect()
    tracemalloc.start()
    snapshot = observe_sparse_tables(document, chunks)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "size": size,
        "chunks": len(chunks),
        "objects": len(document.objects),
        "edges": len(snapshot.provenance_edges),
        "proof_digest": proof_digest(snapshot),
        "seconds": timings,
        "median_seconds": median(timings),
        "peak_python_bytes": peak,
        "peak_rss_bytes": rss if sys.platform == "darwin" else rss * 1024,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("size", choices=SIZES)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--min-speedup", type=float)
    options = parser.parse_args()
    if options.repeats < 1 or (options.min_speedup and not options.baseline):
        parser.error("use positive repeats and supply a baseline for speed comparisons")
    result = measure(options.size, options.repeats)
    if options.baseline:
        previous = json.loads(options.baseline.read_text(encoding="utf-8"))
        if result["proof_digest"] != previous["proof_digest"]:
            raise SystemExit("native mapping proofs differ")
        result["speedup"] = previous["median_seconds"] / result["median_seconds"]
    print(json.dumps(result, sort_keys=True))
    if options.min_speedup and result["speedup"] < options.min_speedup:
        raise SystemExit("observed speedup is below the requested threshold")
