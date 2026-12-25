-- V1-V4 usage cannot prove a route or preparation round. Keep those fields
-- unknown for historical rows instead of inferring them from model names.
ALTER TABLE llm_usage_ledger
    ADD COLUMN route text CHECK (route IN (
        '/v1/chat/completions', '/v1/embeddings', '/v1/rerank', '/v1/unmetered-external'
    )),
    ADD COLUMN repetition integer CHECK (repetition IS NULL OR (repetition > 0 AND phase <> 'review')),
    ADD COLUMN warmup_index integer CHECK (
        warmup_index IS NULL OR (phase = 'warmup' AND repetition IS NOT NULL AND warmup_index > 0)
    );
