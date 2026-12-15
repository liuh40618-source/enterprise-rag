from __future__ import annotations

import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import db
from .api import admin, connectors, conversations, documents, external, kb, query, realtime
from .config import settings
from .services import embeddings, llm, observability, ratelimit, security

# 先从 LogRecord 工厂层兜底 request_id：Logger 上的 Filter 只作用于该 Logger
# 自己创建的记录，子 logger 传播到 root handler 时会漏掉，导致格式化报错。
observability.install_request_id_factory()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] [req=%(request_id)s] %(message)s",
)
# 再给所有 handler 挂 Filter，覆盖「已有 handler 在工厂安装前创建」的场景。
for _handler in logging.getLogger().handlers:
    _handler.addFilter(observability.RequestIdFilter())
logger = logging.getLogger(__name__)
_BOOT_TIME = time.monotonic()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("服务启动中…")
    # 生产配置门禁必须放在任何外部连接之前：
    # 配置不安全时直接拒绝启动，而不是"跑起来再说"
    settings.assert_production_ready(strict=settings.strict_security)
    await db.init_db()
    await embeddings.init_embeddings()
    await llm.init_llm()
    logger.info("服务就绪（任务由独立 worker 进程消费），监听 0.0.0.0:8000")
    yield
    logger.info("服务关闭中…")
    await llm.close_llm()
    await embeddings.close_embeddings()
    await db.close_db()


app = FastAPI(
    title="企业级 RAG 知识库问答",
    description="PostgreSQL + pgvector + Ollama(bge-m3) + OpenAI 兼容大模型",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(documents.router, prefix="/api/v1")
app.include_router(query.router, prefix="/api/v1")
app.include_router(conversations.router, prefix="/api/v1")
app.include_router(connectors.router, prefix="/api/v1")
app.include_router(external.router, prefix="/api/v1")
app.include_router(admin.router, prefix="/api/v1/admin")
app.include_router(kb.router, prefix="/api/v1")
app.include_router(realtime.router)

# 前端页面同源托管；严格模式只放行配置的 Origin，调试模式才放开 *
app.add_middleware(
    CORSMiddleware,
    allow_origins=security.cors_origins(),
    allow_credentials=settings.security_dev_mode,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------- 限流

@app.middleware("http")
async def rate_limit_guard(request: Request, call_next):
    """令牌桶限流。只对命中的路由生效，超限返回 429。"""
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return await call_next(request)
    client_ip = request.client.host if request.client else "unknown"
    allowed, headers = ratelimit.limiter.check(client_ip, request.url.path)
    if not allowed:
        observability.metrics.inc(
            "rate_limit_rejected_total", labels={"path": _route_label(request.url.path)}
        )
        response = JSONResponse(
            status_code=429,
            content={"detail": "请求过于频繁，请稍后再试"},
            headers=headers,
        )
        response.headers["X-Request-ID"] = observability.current_request_id()
        return response

    response = await call_next(request)
    for k, v in headers.items():
        response.headers[k] = v
    return response


# ---------------------------------------------------------------- 可观测性

@app.middleware("http")
async def observability_middleware(request: Request, call_next):
    """给每个请求分配 request_id、计时、记指标。

    放在 identity_guard 之前注册 = 实际执行时包在最外层，
    这样 401/403 被拦下的请求也能拿到 request_id。
    """
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
    token = observability.set_context(rid)
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = rid
        return response
    except Exception:
        observability.metrics.inc("http_requests_total", labels={"status": "500"})
        raise
    finally:
        elapsed = time.perf_counter() - started
        labels = {
            "method": request.method,
            "status": str(status),
            "path": _route_label(request.url.path),
        }
        observability.metrics.inc("http_requests_total", labels=labels)
        observability.metrics.observe("http_request_duration_seconds", elapsed, labels)
        observability.reset_context(token)


def _route_label(path: str) -> str:
    """把 /api/v1/documents/uuid 收敛成 /api/v1/documents/{id}，避免基数爆炸。"""
    import re
    path = re.sub(r"/[0-9a-f]{8}-[0-9a-f-]{27,}", "/{id}", path, flags=re.I)
    path = re.sub(r"/\d+", "/{id}", path)
    return path


# 严格模式：用户接口必须带绑定 tenant/user 的短期票据，禁止客户端自报身份
_TICKET_EXEMPT = {
    "/api/v1/admin/login",
    "/api/v1/query/ticket",
}


@app.middleware("http")
async def identity_guard(request: Request, call_next):
    if settings.security_dev_mode:
        return await call_next(request)
    path = request.url.path
    if not path.startswith("/api/v1/") or path in _TICKET_EXEMPT:
        return await call_next(request)
    if path.startswith("/api/v1/admin/"):
        return await call_next(request)
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer ") and security.verify_admin_token(auth.split(" ", 1)[1].strip()):
        return await call_next(request)

    ticket = request.headers.get("x-rag-ticket") or request.query_params.get("ticket")
    identity = security.decode_user_ticket(ticket)
    if identity is None:
        return JSONResponse(status_code=401, content={"detail": "缺少或无效的用户票据"})
    for key, claim in (("tenant_id", "tenant"), ("user_id", "user")):
        supplied = request.query_params.get(key)
        if supplied is not None and supplied != identity[claim]:
            return JSONResponse(status_code=403, content={"detail": "身份与票据不匹配"})
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and "application/json" in request.headers.get("content-type", ""):
        try:
            body = json.loads(await request.body())
        except (ValueError, json.JSONDecodeError):
            body = None
        if isinstance(body, dict):
            for key, claim in (("tenant_id", "tenant"), ("user_id", "user")):
                if key in body and str(body[key]) != identity[claim]:
                    return JSONResponse(status_code=403, content={"detail": "身份与票据不匹配"})
    request.state.identity = identity
    return await call_next(request)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
# 前端 CSS/JS 已拆成独立文件，需要静态路由。放在页面路由之前挂载。
app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    """用户端：只有提问入口。"""
    return FileResponse(WEB_DIR / "index.html")


@app.get("/admin", include_in_schema=False)
async def admin_page() -> FileResponse:
    """管理端：登录后管理数据与看板。"""
    return FileResponse(WEB_DIR / "admin.html")


@app.get("/health", tags=["运维"])
async def health() -> dict:
    """Liveness：只证明进程活着。别在这里查依赖——DB 挂了容器会被反复重启。"""
    return {"status": "ok", "version": "1.0.0"}


@app.get("/health/ready", tags=["运维"])
async def ready() -> JSONResponse:
    """Readiness：真探依赖。任一依赖不通返回 503，流量不该打进来。"""
    import asyncio

    checks: dict[str, dict] = {}

    # 数据库：SELECT 1 比 pg_isready 更能证明连接可用
    try:
        started = time.perf_counter()
        await asyncio.wait_for(db.fetchrow("SELECT 1 AS ok"), timeout=3)
        checks["database"] = {"ok": True, "ms": round((time.perf_counter() - started) * 1000, 1)}
    except Exception as exc:                               # noqa: BLE001
        checks["database"] = {"ok": False, "error": type(exc).__name__}

    # Ollama：只查模型列表，不触发推理
    try:
        import httpx
        started = time.perf_counter()
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            r = await client.get(f"{settings.ollama_base_url}/api/tags")
        names = [m.get("name", "") for m in (r.json().get("models") or [])]
        model_ok = any(n.split(":")[0] == settings.embedding_model for n in names)
        checks["embedding"] = {
            "ok": r.status_code == 200 and model_ok,
            "model": settings.embedding_model,
            "ms": round((time.perf_counter() - started) * 1000, 1),
        }
        if not model_ok:
            checks["embedding"]["error"] = "模型未加载"
    except Exception as exc:                               # noqa: BLE001
        checks["embedding"] = {"ok": False, "error": type(exc).__name__}

    # LLM：只检查配置是否可发起请求，不真的花钱调用
    checks["llm"] = {
        "ok": bool(settings.llm_api_key and not settings.llm_api_key.startswith("sk-替换")),
        "model": settings.llm_model,
        "mode": "configured" if settings.llm_api_key else "missing",
    }

    all_ok = all(c["ok"] for c in checks.values())
    return JSONResponse(
        status_code=200 if all_ok else 503,
        content={"status": "ready" if all_ok else "degraded", "checks": checks},
    )


@app.get("/metrics", tags=["运维"], response_class=PlainTextResponse, include_in_schema=False)
async def metrics() -> str:
    """Prometheus 文本格式指标。进程内聚合，多实例需外部采集后汇总。"""
    observability.metrics.gauge("process_uptime_seconds", time.monotonic() - _BOOT_TIME)
    return observability.metrics.prometheus()
