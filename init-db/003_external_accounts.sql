-- 外部知识库账号授权：OAuth 登录后保存 token，用于拉取用户自己的知识库
CREATE TABLE IF NOT EXISTS external_accounts (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id     TEXT NOT NULL,
    provider      TEXT NOT NULL,
    account_id    TEXT,
    account_name  TEXT,
    access_token  TEXT NOT NULL,
    refresh_token TEXT,
    expires_at    TIMESTAMPTZ,
    scope         TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, provider)
);

CREATE INDEX IF NOT EXISTS idx_external_accounts_tenant
    ON external_accounts (tenant_id, provider);

-- OAuth state 防 CSRF，一次性使用
CREATE TABLE IF NOT EXISTS oauth_states (
    state      TEXT PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    provider   TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_oauth_states_created
    ON oauth_states (created_at);
