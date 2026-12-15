-- ============================================================
-- 企业级 RAG 知识库 · 初始化脚本
-- 镜像：pgvector/pgvector:pg16
-- 注意：EMBEDDING_DIM 变更时需同步修改下方 vector(1024)
-- ============================================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- pg_trgm 中文相似度阈值放宽（默认 0.3 对中文偏严）
-- 用 ALTER DATABASE 持久化，set_limit() 只对当前会话生效
DO $$
BEGIN
    EXECUTE format('ALTER DATABASE %I SET pg_trgm.similarity_threshold = 0.1', current_database());
    EXECUTE format('ALTER DATABASE %I SET hnsw.ef_search = 100', current_database());
END
$$;

-- ---------- 文档表 ----------
CREATE TABLE IF NOT EXISTS documents (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     TEXT        NOT NULL DEFAULT 'default',
    filename      TEXT        NOT NULL,
    content_type  TEXT,
    size_bytes    BIGINT      NOT NULL DEFAULT 0,
    sha256        CHAR(64),
    status        TEXT        NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'processing', 'ready', 'failed')),
    error         TEXT,
    chunk_count   INT         NOT NULL DEFAULT 0,
    metadata      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 同一租户下同一文件只入一次库（断点续传/重复上传直接复用）
CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_tenant_sha
    ON documents (tenant_id, sha256)
    WHERE sha256 IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_documents_tenant ON documents (tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents (status);
CREATE INDEX IF NOT EXISTS idx_documents_metadata ON documents USING gin (metadata);

-- ---------- 分块表 ----------
CREATE TABLE IF NOT EXISTS chunks (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id  UUID        NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tenant_id    TEXT        NOT NULL DEFAULT 'default',
    ordinal      INT         NOT NULL,
    content      TEXT        NOT NULL,
    char_count   INT         NOT NULL DEFAULT 0,
    metadata     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    embedding    vector(1024) NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (document_id, ordinal)
);

-- HNSW索引：生产首选。支持在索引存在的情况下并发 INSERT，
-- 新写入向量提交后立即可被检索到（这是"及时上传即可查"的关键）。
CREATE INDEX IF NOT EXISTS idx_chunks_embedding_hnsw
    ON chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- 关键词/短语句检索（中文用 pg_trgm，比 to_tsvector('simple') 有效）
CREATE INDEX IF NOT EXISTS idx_chunks_content_trgm
    ON chunks USING gin (content gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_chunks_tenant ON chunks (tenant_id);
CREATE INDEX IF NOT EXISTS idx_chunks_metadata ON chunks USING gin (metadata);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks (document_id);

-- ---------- updated_at 自动维护 ----------
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_documents_updated_at ON documents;
CREATE TRIGGER trg_documents_updated_at
    BEFORE UPDATE ON documents
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------- 便捷统计视图 ----------
CREATE OR REPLACE VIEW v_knowledge_stats AS
SELECT
    tenant_id,
    count(*)                          AS document_count,
    count(*) FILTER (WHERE status = 'ready')   AS ready_count,
    count(*) FILTER (WHERE status = 'failed')  AS failed_count,
    sum(chunk_count)                  AS chunk_count,
    sum(size_bytes)                   AS total_bytes
FROM documents
GROUP BY tenant_id;
