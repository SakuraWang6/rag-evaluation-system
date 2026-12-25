-- A Run can predate the current lease, or exist only because Python requested admission.
-- Zero denotes no confirmed handoff. Never infer an acknowledgement from an old Run.
ALTER TABLE eval_jobs
    ADD COLUMN handoff_epoch bigint NOT NULL DEFAULT 0 CHECK (handoff_epoch BETWEEN 0 AND lease_epoch);
