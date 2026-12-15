"""阶段4 工程化测试：限流、幂等、Docker、CI、前端拆分。

纯离线，不连数据库、不构建镜像。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services import ratelimit  # noqa: E402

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
    print("== 1. 令牌桶限流 ==")
    limiter = ratelimit.TokenBucketLimiter()
    limiter.configure([("/test", 3, 0.0)])   # 不补充，3 次用尽
    results = [limiter.check("ip1", "/test") for _ in range(4)]
    check("前 3 次允许", all(r[0] for r in results[:3]))
    check("第 4 次拒绝", results[3][0] is False)
    check("返回剩余量", results[2][1]["X-RateLimit-Limit"] == "3")

    check("不同 IP 独立", limiter.check("ip2", "/test")[0] is True)
    check("未命中规则放行", limiter.check("ip1", "/other")[0] is True)

    limiter.configure([("/refill", 2, 10.0)])
    limiter.check("ip3", "/refill")
    limiter.check("ip3", "/refill")
    check("用尽后拒绝", limiter.check("ip3", "/refill")[0] is False)
    await asyncio.sleep(0.15)
    check("随时间补充", limiter.check("ip3", "/refill")[0] is True)

    limiter.reset()
    check("reset 清空", limiter.check("ip1", "/test")[0] is True)

    print("\n== 2. 生产规则 ==")
    rules = ratelimit.limiter._rules
    check("登录有限流", any("login" in p for p, _, _ in rules))
    check("问答有限流", any("query/ask" in p for p, _, _ in rules))
    check("上传有限流", any("upload" in p for p, _, _ in rules))

    print("\n== 3. 幂等服务 ==")
    from app.services import idempotency
    src = (ROOT / "app" / "services" / "idempotency.py").read_text(encoding="utf-8")
    check("提供 once()", "async def once(" in src)
    check("失败释放 key", "DELETE FROM idempotency_keys" in src)
    check("并发靠主键冲突", "ON CONFLICT (key) DO NOTHING" in src)
    check("有自定义异常", "class DuplicateRequest" in src)

    migration = ROOT / "init-db" / "008_idempotency.sql"
    check("008 迁移存在", migration.exists())
    if migration.exists():
        check("建幂等表", "CREATE TABLE IF NOT EXISTS idempotency_keys" in migration.read_text(encoding="utf-8"))

    print("\n== 4. Docker 加固 ==")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    check("多阶段构建", " AS builder" in dockerfile)
    check("非 root 用户", "USER rag" in dockerfile)
    check("使用 lock 文件", "requirements.lock.txt" in dockerfile)
    check("readiness 探针", "/health/ready" in dockerfile)
    check("不写 pyc", "PYTHONDONTWRITEBYTECODE=1" in dockerfile)

    print("\n== 5. CI ==")
    ci = ROOT / ".github" / "workflows" / "ci.yml"
    check("CI 文件存在", ci.exists())
    if ci.exists():
        text = ci.read_text(encoding="utf-8")
        check("跑离线回归", "scripts/check.py" in text)
        check("检查非 root", "test \"$USER\" = \"rag\"" in text)
        check("有构建任务", "docker build" in text)

    print("\n== 6. 前端拆分 ==")
    for name in ("admin", "index"):
        html = (ROOT / "web" / f"{name}.html").read_text(encoding="utf-8")
        js = ROOT / "web" / "assets" / f"{name}.js"
        css = ROOT / "web" / "assets" / f"{name}.css"
        check(f"{name} JS 已拆出", js.exists() and f"assets/{name}.js" in html)
        check(f"{name} CSS 已拆出", css.exists() and f"assets/{name}.css" in html)
        check(f"{name} HTML 无内联 script", "<script>" not in html)
        check(f"{name} HTML 无内联 style", "<style>" not in html)

    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    check("静态资源已挂载", 'app.mount("/assets"' in main_src)
    check("限流中间件接入", "rate_limit_guard" in main_src)

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
