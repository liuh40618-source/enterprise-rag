-- 旧版在 asyncpg 的 JSONB 编码器前再次序列化，导致 @> 无法匹配对象。
UPDATE documents SET metadata = CASE
    WHEN (metadata #>> '{}') IS JSON OBJECT THEN (metadata #>> '{}')::jsonb
    ELSE jsonb_build_object('_legacy', metadata) END
WHERE jsonb_typeof(metadata) = 'string';

UPDATE chunks SET metadata = CASE
    WHEN (metadata #>> '{}') IS JSON OBJECT THEN (metadata #>> '{}')::jsonb
    ELSE jsonb_build_object('_legacy', metadata) END
WHERE jsonb_typeof(metadata) = 'string';

UPDATE chunks c
SET metadata = (d.metadata - ARRAY['page','section','char_start','char_end','_legacy']) || c.metadata
FROM documents d
WHERE d.id = c.document_id AND d.tenant_id = c.tenant_id
  AND jsonb_typeof(d.metadata) = 'object' AND jsonb_typeof(c.metadata) = 'object'
  AND c.metadata IS DISTINCT FROM ((d.metadata - ARRAY['page','section','char_start','char_end','_legacy']) || c.metadata);
