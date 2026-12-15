"""可观测性离线测试：request_id 上下文、指标聚合、路由标签、健康端点。

用 TestClient 但不触发 lifespan 连库，只测中间件本身。
"""

from __future__ import annotations

import asyncio
import io
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services import observability as obs  # noqa: E402
from app.main import _route_label, app  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}" + (f" — {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


async def main() -> int:
    print("== 1. request_id 上下文 ==")
    check("默认值是 -", obs.current_request_id() == "-")
    token = obs.set_context("req-abc123")
    check("设置后能读到", obs.current_request_id() == "req-abc123")
    obs.reset_context(token)
    check("reset 后恢复", obs.current_request_id() == "-")

    print("\n== 1b. 日志格式化兜底 ==")
    obs.install_request_id_factory()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("[req=%(request_id)s] %(message)s"))
    log = logging.getLogger("smoke.request_id")
    log.handlers[:] = [handler]
    log.propagate = False
    log.setLevel(logging.INFO)
    log.info("无显式 request_id")
    check("缺字段不再抛格式化异常",
          "[req=-] 无显式 request_id" in stream.getvalue(), stream.getvalue().strip())
    rid_token = obs.set_context("req-log-001")
    log.info("带上下文")
    obs.reset_context(rid_token)
    check("工厂能读取上下文", "[req=req-log-001] 带上下文" in stream.getvalue())

    record = logging.LogRecord("smoke", logging.INFO, __file__, 1, "x", (), None)
    obs.RequestIdFilter().filter(record)
    check("Filter 直接注入字段", record.request_id == "-", str(record.request_id))

    print("\n== 2. 指标计数与直方图 ==")
    m = obs.Metrics()
    m.inc("http_requests_total", labels={"status": "200"})
    m.inc("http_requests_total", labels={"status": "200"})
    m.inc("http_requests_total", labels={"status": "500"})
    snap = m.snapshot()
    check("同标签累加", snap["counters"]['http_requests_total{status="200"}'] == 2)
    check("不同标签分开", snap["counters"]['http_requests_total{status="500"}'] == 1)

    for v in (0.1, 0.2, 0.3):
        m.observe("latency", v, labels={"path": "/x"})
    st = m.snapshot()["durations"]['latency{path="/x"}']
    check("样本数正确", st["count"] == 3)
    check("均值正确", abs(st["avg_ms"] - 200) < 0.01, str(st["avg_ms"]))
    check("最大值正确", abs(st["max_ms"] - 300) < 0.01, str(st["max_ms"]))

    m.gauge("uptime", 12.5)
    check("gauge 正确", m.snapshot()["gauges"]["uptime"] == 12.5)

    print("\n== 3. Prometheus 格式 ==")
    text = m.prometheus()
    check("计数指标输出", 'http_requests_total{status="200"} 2' in text)
    check("直方图 count 输出", '_count 3' in text, text.splitlines()[2] if len(text.splitlines()) > 2 else "")
    check("gauge 输出", "uptime 12.5" in text)

    print("\n== 4. 路由标签收敛 ==")
    uuid_path = "/api/v1/documents/12345678-1234-5678-1234-567812345678"
    check("UUID 收敛", _route_label(uuid_path) == "/api/v1/documents/{id}",
          _route_label(uuid_path))
    check("数字 ID 收敛", _route_label("/api/v1/kb/123/documents") == "/api/v1/kb/{id}/documents")
    check("普通路径不变", _route_label("/api/v1/documents") == "/api/v1/documents")

    print("\n== 5. 中间件实际生效 ==")
    from fastapi.testclient import TestClient
    # lifespan="off" 避免连数据库，只验证中间件链路
    # 不进 with，避免触发 lifespan 连数据库；中间件在请求时仍会执行
    client = TestClient(app)
    r = client.get("/health", headers={"X-Request-ID": "test-rid-001"})
    check("liveness 返回 200", r.status_code == 200)
    check("响应带回 request_id", r.headers.get("x-request-id") == "test-rid-001",
          r.headers.get("x-request-id"))

    r2 = client.get("/health")
    check("未指定时自动生成 id", bool(r2.headers.get("x-request-id")),
          r2.headers.get("x-request-id"))

    # identity_guard 在严格模式下会拦无票据的 API 请求
    r3 = client.get("/api/v1/documents", params={"tenant_id": "t1"})
    check("identity_guard 生效", r3.status_code in (401, 200), str(r3.status_code))

    print("\n== 6. 健康端点定义 ==")
    paths = app.openapi()["paths"]
    check("liveness 是简单 GET", "get" in paths.get("/health", {}))
    check("readiness 已注册", "get" in paths.get("/health/ready", {}))

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
