-- A lease retry, a replica handoff and a JVM restart all keep the original trace.
ALTER TABLE eval_jobs ADD COLUMN trace_id text NOT NULL
    DEFAULT ('tr_' || replace(gen_random_uuid()::text, '-', ''))
    CHECK (trace_id ~ '^(tr_[a-fA-F0-9]{4,64}|[a-fA-F0-9]{32})$');
CREATE TRIGGER immutable_job_trace BEFORE UPDATE OF trace_id ON eval_jobs
    FOR EACH ROW EXECUTE FUNCTION forbid_job_rewrite();

-- Older events lack run-local counts. Readers reset to the current snapshot at this boundary.
ALTER TABLE run_events
    ADD COLUMN job_status text,
    ADD COLUMN job_completed integer,
    ADD COLUMN job_total integer,
    ADD COLUMN case_id text,
    ADD COLUMN repetition integer,
    ADD CHECK (job_completed BETWEEN 0 AND job_total),
    ADD CHECK ((case_id IS NULL AND repetition IS NULL)
               OR (visibility = 'DEV' AND case_id IS NOT NULL AND repetition IS NOT NULL AND repetition > 0));
CREATE INDEX run_events_replay ON run_events (job_id, seq);


-- A sealed cursor must not expose the number of checkpoint, model or retry events.
ALTER TABLE study_event_cursors
    ADD COLUMN progress_seq bigint NOT NULL DEFAULT 0,
    ADD COLUMN last_completed bigint,
    ADD COLUMN last_status text;

CREATE VIEW study_progress AS
SELECT s.study_id, s.owner_id, (s.manifest->>'queries')::bigint AS total,
       COALESCE(sum(j.completed), 0) AS completed,
       CASE
           WHEN x.study_id IS NOT NULL THEN
               CASE WHEN bool_or(j.status='NEEDS_REVIEW') THEN 'STOPPED_PENDING_REVIEW' ELSE 'STOPPED' END
           WHEN count(j.job_id)=0 THEN 'PENDING'
           WHEN bool_and(j.status='COMPLETED') THEN 'COMPLETED'
           WHEN bool_and(j.status IN ('COMPLETED','FAILED','CANCELLED')) THEN 'FAILED'
           WHEN bool_or(j.status='NEEDS_REVIEW') THEN 'NEEDS_REVIEW'
           WHEN bool_and(j.status='QUEUED') THEN 'QUEUED'
           WHEN bool_and(j.status IN ('PREPARING','QUEUED')) THEN 'PREPARING'
           WHEN bool_and(j.status IN ('PUBLISHING','COMPLETED')) THEN 'PUBLISHING'
           ELSE 'RUNNING'
       END AS status
FROM eval_studies s LEFT JOIN eval_jobs j USING(study_id)
LEFT JOIN study_cancellations x USING(study_id)
GROUP BY s.study_id, x.study_id;

UPDATE study_event_cursors c SET progress_seq=1, last_status=p.status, last_completed=p.completed
FROM study_progress p WHERE c.study_id=p.study_id;
