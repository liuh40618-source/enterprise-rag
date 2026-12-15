-- 幂等键表：外部 webhook / 重复提交场景
-- 详细语义见 app/services/idempotency.py

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key        TEXT        PRIMARY KEY,
    tenant_id  TEXT        NOT NULL DEFAULT 'default',
    operation  TEXT        NOT NULL,
    result     JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_idempotency_created
    ON idempotency_keys (created_at);
