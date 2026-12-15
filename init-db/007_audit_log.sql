-- ============================================================
-- 全量操作审计日志
--
-- 005_settings.sql 里的 settings_audit 只记参数变更，范围太窄。
-- 企业级要求回答"谁在什么时候对什么资源做了什么"，文档删除、
-- 权限授予、外部库同步这些高危操作都必须留痕。
--
-- 设计：
-- 1. 一行一个动作，old_value / new_value 用 jsonb 存差异，不做宽表。
-- 2. 审计是**追加写**，永不 UPDATE/DELETE。需要保留多年时用分区表，
--    现阶段量级不大，先保持简单。
-- 3. actor 来自管理端 token 声明；IP / UA 由请求上下文传入。
-- 4. 绝不记录密码、token、API key——只记资源标识与动作。
-- ============================================================

CREATE TABLE IF NOT EXISTS audit_log (
    id            BIGSERIAL   PRIMARY KEY,
    tenant_id     TEXT        NOT NULL DEFAULT 'default',
    actor         TEXT        NOT NULL DEFAULT 'admin',
    actor_role    TEXT        NOT NULL DEFAULT 'admin',
    action        TEXT        NOT NULL,
    resource_type TEXT        NOT NULL,
    resource_id   TEXT,
    summary       TEXT        NOT NULL DEFAULT '',
    old_value     JSONB,
    new_value     JSONB,
    ip_address    INET,
    user_agent    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audit_tenant_time
    ON audit_log (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_resource
    ON audit_log (resource_type, resource_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_action_time
    ON audit_log (action, created_at DESC);
