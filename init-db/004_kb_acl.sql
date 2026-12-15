-- ============================================================
-- 知识库（kb）与访问控制
--
-- 设计取舍：
-- 1. 未注册任何知识库的租户 = 老的单库模式，检索只限定在 kb_id='default'，
--    不做用户权限校验。这样历史租户和现有测试不用改数据。
-- 2. 一旦租户注册了知识库，就强制走 kb_permissions：用户没授权 = 查不到任何东西（fail closed）。
-- 3. 上下架用两个开关分层：文档级 is_enabled（整篇下架）、切片级 is_active（后台禁用脏切片）。
-- ============================================================

CREATE TABLE IF NOT EXISTS knowledge_bases (
    tenant_id   TEXT        NOT NULL DEFAULT 'default',
    id          TEXT        NOT NULL,
    name        TEXT        NOT NULL,
    description TEXT        NOT NULL DEFAULT '',
    is_enabled  BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id)
);

CREATE TABLE IF NOT EXISTS users (
    tenant_id    TEXT        NOT NULL DEFAULT 'default',
    user_id      TEXT        NOT NULL,
    display_name TEXT        NOT NULL DEFAULT '',
    role         TEXT        NOT NULL DEFAULT 'viewer',
    dept         TEXT        NOT NULL DEFAULT '',
    acl_tags     TEXT[]      NOT NULL DEFAULT '{}',
    is_active    BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id)
);

CREATE TABLE IF NOT EXISTS kb_permissions (
    tenant_id TEXT NOT NULL DEFAULT 'default',
    user_id   TEXT NOT NULL,
    kb_id     TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id, kb_id),
    FOREIGN KEY (tenant_id, kb_id)
        REFERENCES knowledge_bases (tenant_id, id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, user_id)
        REFERENCES users (tenant_id, user_id) ON DELETE CASCADE
);

ALTER TABLE documents ADD COLUMN IF NOT EXISTS kb_id      TEXT    NOT NULL DEFAULT 'default';
ALTER TABLE documents ADD COLUMN IF NOT EXISTS is_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE chunks    ADD COLUMN IF NOT EXISTS kb_id      TEXT    NOT NULL DEFAULT 'default';
ALTER TABLE chunks    ADD COLUMN IF NOT EXISTS is_active  BOOLEAN NOT NULL DEFAULT TRUE;

-- 存量数据统一归入默认知识库
UPDATE documents SET kb_id = 'default' WHERE kb_id IS NULL OR kb_id = '';
UPDATE chunks    SET kb_id = 'default' WHERE kb_id IS NULL OR kb_id = '';

CREATE INDEX IF NOT EXISTS idx_documents_kb
    ON documents (tenant_id, kb_id, is_enabled, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chunks_kb_active
    ON chunks (tenant_id, kb_id, is_active);
CREATE INDEX IF NOT EXISTS idx_kb_permissions_user
    ON kb_permissions (tenant_id, user_id);

-- default 租户开箱可用：一个默认知识库 + 一个匿名用户
INSERT INTO knowledge_bases (tenant_id, id, name, description)
VALUES ('default', 'default', '默认知识库', '项目预置知识库')
ON CONFLICT (tenant_id, id) DO NOTHING;

INSERT INTO users (tenant_id, user_id, display_name, role)
VALUES ('default', 'anonymous', '匿名用户', 'viewer')
ON CONFLICT (tenant_id, user_id) DO NOTHING;

INSERT INTO kb_permissions (tenant_id, user_id, kb_id)
VALUES ('default', 'anonymous', 'default')
ON CONFLICT (tenant_id, user_id, kb_id) DO NOTHING;
