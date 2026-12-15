"""版本化数据库迁移。

为什么不用"表是否存在"判断：
- 表存在但结构变了（比如忘了跑 ALTER），旧机制检测不到
- 没有版本记录，不知道某个库跑到哪一版
- SQL 文件被改过也没有告警

设计：
- init-db/NNN_name.sql 按文件名排序就是执行顺序
- schema_migrations 记录版本号 + 内容校验和
- 校验和变了就报错，逼你新建迁移而不是改历史文件
- 存量库首次运行时自动 baseline：把"表已存在"的旧迁移标记为已应用，
  不重复建表，也不会把新迁移误跳过去

用法：
    python scripts/migrate.py status      # 看各版本状态
    python scripts/migrate.py up          # 应用到最新
    python scripts/migrate.py up --dry-run
    python scripts/migrate.py baseline    # 只标记存量，不执行新迁移
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db                                    # noqa: E402
from app.config import settings                       # noqa: E402

MIGRATIONS_DIR = ROOT / "init-db"

# 存量库识别：这些版本对应的表如果存在，说明历史上已经手工执行过，
# 直接 baseline 标记，不重跑（重跑虽幂等，但会打乱 applied_at 语义）
BASELINE_TABLES: dict[str, str] = {
    "001_init": "documents",
    "002_async_memory": "async_jobs",
    "003_external_accounts": "external_accounts",
    "004_kb_acl": "knowledge_bases",
    "005_settings": "app_settings",
    "006_external_sources": "external_sources",
}

VERSION_RE = re.compile(r"^(\d{3})_([a-z0-9_]+)\.sql$")


def discover() -> list[dict]:
    """扫描迁移文件，返回按版本排序的清单。"""
    items = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        m = VERSION_RE.match(path.name)
        if not m:
            continue
        content = path.read_text(encoding="utf-8")
        items.append({
            "version": m.group(1),
            "name": path.stem,
            "path": path,
            "checksum": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "content": content,
        })
    versions = [i["version"] for i in items]
    dupes = {v for v in versions if versions.count(v) > 1}
    if dupes:
        raise RuntimeError(f"迁移版本号重复：{sorted(dupes)}")
    return items


async def ensure_table() -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     TEXT        PRIMARY KEY,
            name        TEXT        NOT NULL,
            checksum    TEXT        NOT NULL,
            applied_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            applied_by  TEXT        NOT NULL DEFAULT 'migrate',
            baseline    BOOLEAN     NOT NULL DEFAULT FALSE,
            duration_ms INT         NOT NULL DEFAULT 0
        )
    """)


async def records() -> dict[str, dict]:
    rows = await db.fetch("SELECT * FROM schema_migrations ORDER BY version")
    return {r["version"]: dict(r) for r in rows}


async def table_exists(name: str) -> bool:
    row = await db.fetchrow("SELECT to_regclass($1) IS NOT NULL AS ok", f"public.{name}")
    return bool(row and row["ok"])


async def mark(item: dict, baseline: bool, duration_ms: int = 0) -> None:
    await db.execute(
        """
        INSERT INTO schema_migrations
            (version, name, checksum, applied_by, baseline, duration_ms)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (version) DO UPDATE SET
            checksum = EXCLUDED.checksum,
            applied_at = now(),
            applied_by = EXCLUDED.applied_by,
            baseline = EXCLUDED.baseline,
            duration_ms = EXCLUDED.duration_ms
        """,
        item["version"], item["name"], item["checksum"],
        os.getenv("USER") or os.getenv("USERNAME") or "migrate",
        baseline, duration_ms,
    )


async def cmd_status() -> int:
    items = discover()
    await ensure_table()
    applied = await records()

    print(f"数据库：{settings.database_url or settings.dsn}")
    print(f"迁移目录：{MIGRATIONS_DIR}")
    print("-" * 74)
    print(f"{'版本':<8}{'名称':<28}{'状态':<14}{'校验和':<12}")
    print("-" * 74)

    pending = 0
    mismatch = 0
    for item in items:
        rec = applied.get(item["version"])
        if not rec:
            status = "待应用"
            pending += 1
        elif rec["checksum"] != item["checksum"]:
            status = "!! 校验和不符"
            mismatch += 1
        elif rec["baseline"]:
            status = "存量标记"
        else:
            status = "已应用"
        print(f"{item['version']:<8}{item['name']:<28}{status:<14}{item['checksum'][:8]:<12}")

    print("-" * 74)
    print(f"共 {len(items)} 个迁移，{pending} 个待处理，{mismatch} 个校验和不符")
    return 1 if mismatch else 0


async def cmd_up(dry_run: bool, baseline_only: bool) -> int:
    items = discover()
    await ensure_table()
    applied = await records()

    todo = []
    for item in items:
        rec = applied.get(item["version"])
        if rec:
            if rec["checksum"] != item["checksum"]:
                print(f"[ERROR] {item['name']} 的 checksum 变了。")
                print("        迁移文件一旦应用就不能改。请新建下一个版本。")
                return 1
            continue
        todo.append(item)

    if not todo:
        print("没有待应用的迁移")
        return 0

    print(f"待处理 {len(todo)} 个迁移" + ("（dry-run，不落库）" if dry_run else ""))
    for item in todo:
        table = BASELINE_TABLES.get(item["name"])
        is_baseline = bool(table and await table_exists(table))
        label = "存量标记" if is_baseline else "执行"

        if dry_run:
            print(f"  [DRY-RUN] {item['name']} → {label}")
            continue

        if baseline_only and not is_baseline:
            print(f"  [SKIP]   {item['name']} → 非存量迁移，baseline 模式跳过")
            continue

        started = time.perf_counter()
        if is_baseline:
            await mark(item, baseline=True)
        else:
            try:
                # asyncpg 的 execute 支持多语句；ON_ERROR_STOP 语义由
                # "整批在一个隐式事务里执行" 保证：失败时抛异常，不记版本
                await db.execute(item["content"])
            except Exception as exc:                       # noqa: BLE001
                print(f"  [FAIL]   {item['name']} — {exc}")
                return 1
            duration_ms = int((time.perf_counter() - started) * 1000)
            await mark(item, baseline=False, duration_ms=duration_ms)

        print(f"  [OK]     {item['name']} → {label}")

    print("迁移完成")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="版本化数据库迁移")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="查看迁移状态")
    up = sub.add_parser("up", help="应用迁移")
    up.add_argument("--dry-run", action="store_true")
    up.add_argument("--baseline-only", action="store_true", help="只标记存量，不执行新迁移")
    sub.add_parser("baseline", help="等同于 up --baseline-only")
    args = ap.parse_args()

    async def run() -> int:
        await db.init_db()
        try:
            if args.cmd == "status":
                return await cmd_status()
            if args.cmd == "baseline":
                return await cmd_up(dry_run=False, baseline_only=True)
            return await cmd_up(dry_run=args.dry_run, baseline_only=args.baseline_only)
        finally:
            await db.close_db()

    try:
        return asyncio.run(run())
    except Exception as exc:                               # noqa: BLE001
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
