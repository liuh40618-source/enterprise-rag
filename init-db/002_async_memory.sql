-- ============================================================
-- 迁移 002：异步多进程任务队列 + 短期记忆 + 长期记忆
-- 全新部署：随 docker-entrypoint-initdb.d 自动执行
-- 已有库：psql -f init-db/002_async_memory.sql
-- ============================================================

-- ---------- 1. 异步任务队列（多进程安全） ----------
CREATE TABLE IF NOT EXISTS async_jobs (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    job_type      TEXT        NOT NULL,
    tenant_id     TEXT        NOT NULL DEFAULT 'default',
    payload       JSONB       NOT NULL DEFAULT '{}'::jsonb,
    status        TEXT        NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts      INT         NOT NULL DEFAULT 0,
    max_attempts  INT         NOT NULL DEFAULT 3,
    run_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    locked_at     TIMESTAMPTZ,
    locked_by     TEXT,
    last_error    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ
);

-- worker 抢任务：WHERE status='queued' AND run_at<=now() ORDER BY run_at FOR UPDATE SKIP LOCKED
CREATE INDEX IF NOT EXISTS idx_async_jobs_claim
    ON async_jobs (status, run_at, created_at);
CREATE INDEX IF NOT EXISTS idx_async_jobs_type ON async_jobs (job_type, status);
CREATE INDEX IF NOT EXISTS idx_async_jobs_cleanup
    ON async_jobs (finished_at) WHERE status IN ('done', 'failed');

-- ---------- 2. 短期记忆：会话与消息 ----------
CREATE TABLE IF NOT EXISTS conversations (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id   TEXT        NOT NULL DEFAULT 'default',
    title       TEXT        NOT NULL DEFAULT '新会话',
    metadata    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_conversations_tenant
    ON conversations (tenant_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS conversation_messages (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id  UUID        NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    tenant_id        TEXT        NOT NULL DEFAULT 'default',
    role             TEXT        NOT NULL CHECK (role IN ('user', 'assistant')),
    content          TEXT        NOT NULL,
    sources          JSONB       NOT NULL DEFAULT '[]'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON conversation_messages (conversation_id, created_at);

-- ---------- 3. 长期记忆：抽取的事实 + 向量 ----------
CREATE TABLE IF NOT EXISTS memories (
    id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id              TEXT        NOT NULL DEFAULT 'default',
    source_conversation_id UUID        REFERENCES conversations(id) ON DELETE SET NULL,
    content                TEXT        NOT NULL,
    embedding              vector(1024) NOT NULL,
    metadata               JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 同租户同内容只存一条，避免事实重复（表达式唯一索引）
CREATE UNIQUE INDEX IF NOT EXISTS uq_memories_tenant_content
    ON memories (tenant_id, md5(content));

CREATE INDEX IF NOT EXISTS idx_memories_embedding_hnsw
    ON memories USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);
CREATE INDEX IF NOT EXISTS idx_memories_tenant ON memories (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_metadata ON memories USING gin (metadata);

-- conversations / memories 的 updated_at 自动维护
DROP TRIGGER IF EXISTS trg_conversations_updated_at ON conversations;
CREATE TRIGGER trg_conversations_updated_at
    BEFORE UPDATE ON conversations
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

DROP TRIGGER IF EXISTS trg_memories_updated_at ON memories;
CREATE TRIGGER trg_memories_updated_at
    BEFORE UPDATE ON memories
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------- 4. 统计视图扩展 ----------
CREATE OR REPLACE VIEW v_knowledge_stats AS
SELECT
    d.tenant_id,
    count(DISTINCT d.id)                              AS document_count,
    count(DISTINCT d.id) FILTER (WHERE d.status = 'ready')   AS ready_count,
    count(DISTINCT d.id) FILTER (WHERE d.status = 'failed')  AS failed_count,
    sum(d.chunk_count)                                AS chunk_count,
    sum(d.size_bytes)                                 AS total_bytes,
    (SELECT count(*) FROM conversations c WHERE c.tenant_id = d.tenant_id) AS conversation_count,
    (SELECT count(*) FROM memories m WHERE m.tenant_id = d.tenant_id)      AS memory_count,
    (SELECT count(*) FROM async_jobs j WHERE j.tenant_id = d.tenant_id AND j.status = 'queued') AS queued_jobs
FROM documents d
GROUP BY d.tenant_id;
