import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # PostgreSQL
    database_url: str = ""
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "rag"
    postgres_user: str = "rag"
    postgres_password: str = "rag123"
    db_pool_min: int = 2
    db_pool_max: int = 10

    # 应用
    upload_dir: Path = Field(default=Path("uploads"))
    worker_id: str = ""  # 空则自动用 hostname-pid
    worker_poll_interval: float = 0.5
    job_max_attempts: int = 3

    # 分块
    chunk_size: int = 800
    chunk_overlap: int = 120
    hierarchical_chunks: bool = False
    parent_chunk_size: int = Field(default=1600, ge=1200, le=2000)
    child_chunk_size: int = Field(default=400, ge=250, le=450)

    # Embedding
    ollama_base_url: str = "http://localhost:11434"
    embedding_model: str = "bge-m3"
    embedding_dim: int = 1024
    embedding_timeout: int = 120

    # 记忆
    memory_enabled: bool = True
    short_term_turns: int = 6       # 短期记忆：最近 N 轮对话
    memory_top_k: int = 3           # 长期记忆：每次问答注入条数
    memory_similarity_threshold: float = 0.35

    # 检索
    retrieve_candidates: int = 30
    rrf_k: int = 60
    hnsw_ef_search: int = 100
    default_top_k: int = 8
    max_top_k: int = 30
    rerank_enabled: bool = False
    rerank_model: str = "qwen2.5:7b"
    rerank_candidates: int = 20
    rerank_timeout: float = Field(default=30, gt=0)

    # 管理端
    # 推荐存 PBKDF2 哈希（用 scripts/hash_password.py 生成），明文仅本地调试用
    admin_password_hash: str = ""
    admin_password: str = ""
    # 签发登录 token / 用户票据用的独立密钥，严格模式必填
    admin_secret: str = ""
    admin_token_ttl: int = 12 * 3600
    # 只有显式开启调试模式才允许免密、匿名写与客户端自报身份
    security_dev_mode: bool = False
    # 生产配置门禁：默认严格，本地调试可显式设 STRICT_SECURITY=0
    strict_security: bool = True
    admin_allow_passwordless: bool = False
    cors_allow_origins: str = "http://127.0.0.1:8000,http://localhost:8000"
    user_ticket_ttl: int = 3600
    default_tenant_id: str = "default"
    default_user_id: str = "anonymous"

    # 上传限制
    max_upload_bytes: int = 20 * 1024 * 1024

    # LLM（OpenAI 兼容）
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = "sk-替换我"
    llm_model: str = "gpt-4o-mini"
    llm_temperature: float = 0.2
    llm_max_tokens: int = 1500

    def security_issues(self) -> list[str]:
        """返回生产环境的配置问题清单。空列表 = 配置安全。

        这里只做"明确不安全"的判断，不替用户决定业务参数：
        - 调试模式开着 → 匿名写 + Origin 全放，绝不能上生产
        - 免密开着 → 任何人都能拿 admin token
        - 签名密钥缺失或太短 → HMAC 形同虚设
        - 口令是默认值或太短 → 分分钟被爆破
        - LLM key 还是占位符 → 上线即 401
        """
        issues: list[str] = []
        if self.security_dev_mode:
            issues.append("SECURITY_DEV_MODE=1：匿名写与 Origin 白名单已放开，仅限本地调试")
        if self.admin_allow_passwordless:
            issues.append("ADMIN_ALLOW_PASSWORDLESS=1：任何人无需密码即可获得管理端 token")
        if not self.admin_secret or len(self.admin_secret) < 32:
            issues.append("ADMIN_SECRET 未配置或短于 32 字符，请用 secrets.token_urlsafe(48) 生成")
        # 要么配哈希，要么配强明文口令，二选一
        has_hash = self.admin_password_hash.strip().startswith("pbkdf2_sha256$")
        if not has_hash:
            if not self.admin_password or len(self.admin_password) < 12:
                issues.append("ADMIN_PASSWORD 未配置或短于 12 字符；建议改用 ADMIN_PASSWORD_HASH")
            weak = {
                "rag123", "admin", "password", "12345678", "qwerty",
                "password123", "password123456", "admin123", "admin123456",
                "letmein", "welcome", "changeme", "111111", "654321",
            }
            if self.admin_password.lower() in weak:
                issues.append("ADMIN_PASSWORD 使用了常见弱口令")
        elif self.admin_password:
            issues.append("同时配置了 ADMIN_PASSWORD_HASH 与 ADMIN_PASSWORD，请只保留哈希")
        if self.postgres_password in {"rag123", "postgres", "password"}:
            issues.append("POSTGRES_PASSWORD 使用了默认弱口令")
        if self.llm_api_key.startswith("sk-替换") or len(self.llm_api_key) < 16:
            issues.append("LLM_API_KEY 未配置，仍是占位符")
        return issues

    def assert_production_ready(self, strict: bool = True) -> list[str]:
        """启动时的生产配置门禁。

        strict=True 时有问题直接抛异常拒绝启动；False 只记日志。
        本地开发用 STRICT_SECURITY=0 显式关闭，不默认放行。
        """
        # 调试模式是显式声明"我知道不安全"，门禁跳过但留下醒目日志
        if self.security_dev_mode:
            logger.warning("SECURITY_DEV_MODE=1，已跳过生产配置门禁（仅限本地调试）")
            return []

        issues = self.security_issues()
        if issues:
            msg = "生产配置检查未通过：\n  - " + "\n  - ".join(issues)
            if strict:
                raise RuntimeError(msg)
            logger.warning(msg)
        return issues

    @property
    def dsn(self) -> str:
        if self.database_url:
            return self.database_url
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
