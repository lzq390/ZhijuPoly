-- Local Qwen uses its exact tokenizer. The external adapter reserves an upper
-- bound and settles against the independent upstream usage receipt.
BEGIN;
ALTER TABLE openscience_m4.model_requests DROP CONSTRAINT model_requests_check,
    ADD CONSTRAINT model_requests_usage_check CHECK (
        (state='reserved' AND settled_at IS NULL AND input_tokens IS NULL AND output_tokens IS NULL AND estimated_tokens IS NULL)
        OR (state='released' AND settled_at IS NOT NULL AND input_tokens IS NULL AND output_tokens IS NULL AND estimated_tokens IS NULL)
        OR (state='actual' AND settled_at IS NOT NULL AND input_tokens IS NOT NULL
            AND (input_tokens=reserved_input OR (model='deepseek-v4-flash-agent' AND input_tokens BETWEEN 1 AND reserved_input))
            AND output_tokens IS NOT NULL AND output_tokens BETWEEN 0 AND max_output AND estimated_tokens IS NULL)
        OR (state='estimated' AND settled_at IS NOT NULL AND input_tokens IS NULL AND output_tokens IS NULL
            AND estimated_tokens IS NOT NULL AND estimated_tokens=reserved_tokens)
    );
COMMIT;
