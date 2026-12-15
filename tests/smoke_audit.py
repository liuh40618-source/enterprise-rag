"""审计服务离线测试：写入不中断主操作、敏感值处理、查询拼参。

用内存替身模拟 db，不连真实库。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services import audit  # noqa: E402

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


class FakeDB:
    def __init__(self, fail: bool = False) -> None:
        self.rows: list[tuple] = []
        self.queries: list[tuple] = []
        self.fail = fail

    async def execute(self, sql, *args):
        self.queries.append((sql, args))
        if self.fail:
            raise RuntimeError("数据库挂了")
        self.rows.append(args)
        return "INSERT 0 1"

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        return []


async def main() -> int:
    print("== 1. 审计写入 ==")
    fake = FakeDB()
    original = audit.db
    audit.db = fake
    try:
        ok = await audit.record(
            "t1", audit.ACTION_DELETE, audit.RES_DOCUMENT, "doc-1",
            actor="admin", summary="删除文档",
            new_value={"a": 1}, old_value={"b": 2},
            ip_address="127.0.0.1", user_agent="test-agent",
        )
        check("返回成功", ok is True)
        args = fake.rows[0]
        check("租户正确", args[0] == "t1")
        check("操作者正确", args[1] == "admin")
        check("动作正确", args[3] == "delete")
        check("资源类型正确", args[4] == "document")
        check("资源 ID 正确", args[5] == "doc-1")
        check("摘要正确", args[6] == "删除文档")
        check("新值是原生 dict", args[8] == {"a": 1} and isinstance(args[8], dict))
        check("IP 正确", args[9] == "127.0.0.1")
        check("UA 正确", args[10] == "test-agent")

        # 超长摘要要截断，避免撑爆字段
        await audit.record("t1", "update", "document", "d2", summary="x" * 1000)
        check("摘要截断到 500", len(fake.rows[1][6]) == 500)
        await audit.record("t1", "update", "document", "d3", user_agent="y" * 900)
        check("UA 截断到 500", len(fake.rows[2][10]) == 500)

        # TestClient 的 ip 是 "testclient"，inet 列不收；应丢弃而不是报 warning
        await audit.record("t1", "login", "auth", "admin", ip_address="testclient")
        check("非法 IP 被丢弃", fake.rows[3][9] is None, str(fake.rows[3][9]))
    finally:
        audit.db = original

    print("\n== 2. 审计失败不阻断业务 ==")
    broken = FakeDB(fail=True)
    audit.db = broken
    try:
        ok = await audit.record("t1", "delete", "document", "d1")
        check("写入失败返回 False", ok is False)
        check("没有抛异常", True)
    except Exception as e:                                    # noqa: BLE001
        check("没有抛异常", False, repr(e))
    finally:
        audit.db = original

    print("\n== 3. 查询拼参 ==")
    fake = FakeDB()
    audit.db = fake
    try:
        await audit.query("t1", limit=10, offset=5)
        sql, args = fake.queries[-1]
        check("按租户过滤", "tenant_id = $1" in sql)
        check("按时间倒序", "ORDER BY created_at DESC" in sql)
        check("LIMIT/OFFSET 正确", args[-2:] == (10, 5))

        await audit.query("t1", action="delete", resource_type="document",
                          resource_id="d1", limit=20)
        sql, args = fake.queries[-1]
        check("带 action 过滤", "action = $2" in sql)
        check("带 resource_type 过滤", "resource_type = $3" in sql)
        check("带 resource_id 过滤", "resource_id = $4" in sql)
        check("过滤参数值正确", args[1:4] == ("delete", "document", "d1"))
    finally:
        audit.db = original

    print("\n== 4. 迁移文件存在 ==")
    migration = ROOT / "init-db" / "007_audit_log.sql"
    check("007 迁移文件存在", migration.exists())
    if migration.exists():
        sql = migration.read_text(encoding="utf-8")
        check("建了 audit_log 表", "CREATE TABLE IF NOT EXISTS audit_log" in sql)
        check("有租户+时间索引", "idx_audit_tenant_time" in sql)
        check("有资源索引", "idx_audit_resource" in sql)

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
