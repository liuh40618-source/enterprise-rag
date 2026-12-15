-- ============================================================
-- 运行时可调参数（管理端在线调整，无需重启）
--
-- 设计取舍：
-- 1. 不做成一张宽表（一行一堆列），而是 key-value：加参数不用改表结构。
-- 2. 按 tenant_id 存，租户之间互不影响；tenant_id='*' 表示全局默认。
-- 3. 只存**被管理端显式改过**的值。没存过的参数一律回落到 .env / config.py，
--    这样配置文件仍然是唯一的事实来源，数据库只做"覆盖层"。
-- 4. 每次改动写一条审计记录到 settings_audit，出问题能查是谁什么时候改的。
-- ============================================================

CREATE TABLE IF NOT EXISTS app_settings (
    tenant_id  TEXT        NOT NULL DEFAULT '*',
    key        TEXT        NOT NULL,
    value      JSONB       NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by TEXT        NOT NULL DEFAULT 'admin',
    PRIMARY KEY (tenant_id, key)
);

CREATE TABLE IF NOT EXISTS settings_audit (
    id         BIGSERIAL   PRIMARY KEY,
    tenant_id  TEXT        NOT NULL DEFAULT '*',
    key        TEXT        NOT NULL,
    old_value  JSONB,
    new_value  JSONB,
    changed_by TEXT        NOT NULL DEFAULT 'admin',
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_settings_audit_time
    ON settings_audit (changed_at DESC);
