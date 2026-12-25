-- PostgreSQL owns the retry clock across dispatcher replicas. The fifth
-- consecutive failure requires a new operator decision before delivery.
CREATE FUNCTION dispatch_retry_due(failures integer) RETURNS timestamptz
LANGUAGE sql VOLATILE STRICT AS $$
    SELECT CASE WHEN failures >= 5 THEN 'infinity'::timestamptz
                ELSE clock_timestamp() + make_interval(secs => 1 << (failures - 1)) END
$$;

ALTER TABLE eval_jobs
    ADD COLUMN handoff_failures integer NOT NULL DEFAULT 0 CHECK (handoff_failures >= 0),
    ADD COLUMN handoff_due_at timestamptz;

DROP INDEX eval_jobs_queue;
CREATE INDEX eval_jobs_queue ON eval_jobs (COALESCE(handoff_due_at, created_at), job_id)
    WHERE status IN ('QUEUED','INTERRUPTED');

-- Terminal jobs remain immutable. A live Run owns delivery of its own stop.
ALTER TABLE eval_runs
    ADD COLUMN stop_failures integer NOT NULL DEFAULT 0 CHECK (stop_failures >= 0),
    ADD COLUMN stop_due_at timestamptz;
CREATE INDEX pending_stops ON eval_runs (COALESCE(stop_due_at, updated_at), job_id)
    WHERE record_state IN ('pending','running');
