"""Reproduce #16 with the demo's deterministic, public synthetic dev fixtures."""

import json
import uuid
from datetime import datetime, timezone

from report import check_fixtures, summarize
from stack import ROOT, Stack, require

OUTPUT = ROOT / ".workspace" / "backend-benchmarks.json"


def measure(stack, mode, cache):
    row = stack.task(mode)
    ids = ",".join(f"'{uuid.UUID(value)}'" for value in row.pop("ids"))
    row.update(
        stack.db(f"""
        WITH selected AS (SELECT * FROM eval_jobs WHERE job_id IN ({ids})),
        spans AS (
            SELECT j.job_id, min(e.occurred_at) AS began, j.updated_at AS ended
            FROM selected j JOIN run_events e USING(job_id)
            WHERE e.job_status='PREPARING' GROUP BY j.job_id, j.updated_at
        ), ledger AS (SELECT * FROM llm_usage_ledger JOIN selected USING(job_id))
        SELECT json_build_object(
            'jobs', (SELECT count(DISTINCT plan_digest) FROM selected WHERE status='COMPLETED'),
            'cases', (SELECT sum(completed) FROM selected),
            'peak', (SELECT max(n) FROM (SELECT count(*) n FROM spans a JOIN spans b
                      ON a.began BETWEEN b.began AND b.ended GROUP BY a.job_id) t),
            'calls', count(*), 'cache_hits', count(*) FILTER (WHERE outcome='CACHE_HIT' AND cache_hit),
            'upstream', count(*) FILTER (WHERE outcome='SUCCESS' AND NOT cache_hit)
        ) FROM ledger
    """)
    )
    row.update(mode=mode, cache=cache)
    print(json.dumps(row), flush=True)
    return row


def crash(stack):
    row = stack.task("crash")
    [job] = row.pop("ids")
    row.update(
        stack.db(f"""
        WITH selected AS (SELECT job_id FROM eval_jobs WHERE job_id='{uuid.UUID(job)}'),
        ledger AS (SELECT * FROM llm_usage_ledger JOIN selected USING(job_id)),
        cut AS (SELECT min(occurred_at) AS paused FROM run_events JOIN selected USING(job_id)
                WHERE job_status='NEEDS_REVIEW' AND job_completed=5),
        checkpoints AS (
            SELECT c.* FROM eval_case_checkpoints c JOIN eval_runs USING(run_pk) JOIN selected USING(job_id)
            WHERE c.status='VERIFIED'
        )
        SELECT json_build_object(
            'checked', (SELECT count(*) FROM checkpoints),
            'preserved', (SELECT count(*) FROM checkpoints WHERE repetition=1 AND lease_epoch=1),
            'recovered', (SELECT count(*) FROM checkpoints WHERE repetition=2 AND lease_epoch=2),
            'query_pairs', (SELECT count(*) FROM (
                SELECT l.attempt_id FROM ledger l JOIN checkpoints c USING(attempt_id,checkpoint_id,case_id,repetition)
                WHERE l.phase='query' AND outcome='SUCCESS'
                GROUP BY l.attempt_id HAVING count(*)=2 AND count(DISTINCT route)=2) pairs),
            'query_calls', count(*) FILTER (WHERE phase='query'),
            'repeat_checkpoint_calls', count(*) FILTER (
                WHERE phase='query' AND repetition=1 AND created_at >= (SELECT paused FROM cut)),
            'preparation_after_review', count(*) FILTER (
                WHERE phase='ingestion' AND created_at >= (SELECT paused FROM cut)),
            'reviewed', (SELECT paused IS NOT NULL FROM cut),
            'non_success', count(*) FILTER (WHERE outcome!='SUCCESS')
        ) FROM ledger
    """)
    )
    print(json.dumps(row), flush=True)
    return row


def main():
    stack = Stack()
    try:
        stack.start()
        results = {
            "schema": 1,
            "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "environment": stack.environment(),
            "fixtures": stack.task("prepare"),
            "throughput": [],
            "recovery": [],
        }
        check_fixtures(results["fixtures"])
        require(stack.task("warmup")["verified"] == 1, "Warmup verification failed")
        for index in range(3):
            for mode in (
                ["serial", "parallel"] if index % 2 == 0 else ["parallel", "serial"]
            ):
                stack.clear_responses()
                for cache in ("cold", "warm"):
                    row = measure(stack, mode, cache)
                    results["throughput"].append(row)
        stack.enable_crash()
        for _ in range(3):
            results["recovery"].append(crash(stack))
        print("Measuring quota, retry and breaker behavior", flush=True)
        results["gateway"] = stack.task("probe")
        results["sealed"] = stack.budget()
        results["summary"] = summarize(results)
        OUTPUT.parent.mkdir(exist_ok=True)
        OUTPUT.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
        print(json.dumps(results["summary"], indent=2), flush=True)
        print("Saved", OUTPUT.relative_to(ROOT))
    finally:
        stack.close()


if __name__ == "__main__":
    main()
