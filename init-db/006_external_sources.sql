-- ============================================================
-- 外部知识库登记
--
-- 为什么不新建一套"外部库"概念：
-- 外部同步进来的文档本来就落在 documents 表，带 metadata.source / source_id，
-- 并且已经归入某个 kb_id。如果再造一张 external_kbs 表，权限、检索、上下架
-- 都要写两套逻辑，必然漂移。
--
-- 所以这里的定位是**绑定登记表**：
--   (tenant_id, kb_id) 是一个本地知识库
--   provider 是它从哪个外部平台接入（feishu / dingtalk / wecom / generic）
--   一个外部库 = 一个 kb_id + 一条登记
--
-- 删除外部库 = 删登记 + 删该 kb 下的外部文档（本地文档不动）
-- ============================================================

CREATE TABLE IF NOT EXISTS external_sources (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   TEXT        NOT NULL DEFAULT 'default',
    kb_id       TEXT        NOT NULL,
    provider    TEXT        NOT NULL,
    name        TEXT        NOT NULL,
    description TEXT        NOT NULL DEFAULT '',
    -- 同步默认查询词：空则拉全量/最近文档
    default_query TEXT      NOT NULL DEFAULT '',
    -- 每次同步最多拉多少篇，防止一次拉爆
    sync_limit  INT         NOT NULL DEFAULT 50 CHECK (sync_limit BETWEEN 1 AND 500),
    -- 上次同步结果，给前端显示"最后同步于…共 N 篇"
    last_sync_at     TIMESTAMPTZ,
    last_sync_count  INT     NOT NULL DEFAULT 0,
    last_sync_status TEXT    NOT NULL DEFAULT 'never',
    is_enabled  BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- 一个本地知识库只能绑定一个外部来源，避免来源混淆
    UNIQUE (tenant_id, kb_id),
    FOREIGN KEY (tenant_id, kb_id)
        REFERENCES knowledge_bases (tenant_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_external_sources_tenant
    ON external_sources (tenant_id, provider);

-- 外部文档检索加速：按来源定位某租户下属于某 provider 的文档
-- metadata 上已有 GIN 索引，这里再加一个针对 source 的表达式索引，
-- 因为"列出某外部库的全部文档"是管理端高频操作
CREATE INDEX IF NOT EXISTS idx_documents_source
    ON documents (tenant_id, (metadata->>'source'), created_at DESC)
    WHERE metadata ? 'source';
