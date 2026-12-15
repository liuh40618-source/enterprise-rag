"""迁移工具离线测试：文件发现、版本排序、校验和、baseline 映射。

不连数据库，只测可确定性验证的逻辑。真实迁移执行由 migrate.py up 在
有数据库的环境中验证。
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("migrate_tool", ROOT / "scripts" / "migrate.py")
migrate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate)  # type: ignore[union-attr]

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


def main() -> int:
    print("== 1. 迁移文件发现 ==")
    items = migrate.discover()
    check("发现到迁移文件", len(items) >= 6, f"{len(items)} 个")
    versions = [i["version"] for i in items]
    check("按版本号排序", versions == sorted(versions), str(versions))
    check("版本格式统一三位数字", all(len(v) == 3 and v.isdigit() for v in versions))

    names = {i["name"] for i in items}
    expected = {
        "001_init", "002_async_memory", "003_external_accounts",
        "004_kb_acl", "005_settings", "006_external_sources",
    }
    check("现有迁移全部纳入", expected <= names, str(sorted(expected - names)))

    print("\n== 2. 校验和 ==")
    for item in items[:3]:
        content = item["path"].read_text(encoding="utf-8")
        expected_sum = hashlib.sha256(content.encode("utf-8")).hexdigest()
        check(f"{item['name']} 校验和正确", item["checksum"] == expected_sum,
              item["checksum"][:12])
    check("校验和长度 64", all(len(i["checksum"]) == 64 for i in items))

    print("\n== 3. baseline 映射 ==")
    check("6 个存量版本都有映射",
          set(migrate.BASELINE_TABLES) == expected, str(migrate.BASELINE_TABLES))
    check("映射的表名合理",
          all(isinstance(t, str) and t for t in migrate.BASELINE_TABLES.values()))
    # 007 及以后不该被当作存量，否则新迁移会被误跳过
    check("新增版本不在 baseline 里",
          all(not v.startswith("007") for v in migrate.BASELINE_TABLES))

    print("\n== 4. 版本号格式校验 ==")
    check("合法文件名被识别", bool(migrate.VERSION_RE.match("007_add_audit.sql")))
    check("两位版本号被忽略", not migrate.VERSION_RE.match("07_add.sql"))
    check("大写名称被忽略", not migrate.VERSION_RE.match("007_Add.sql"))
    check("中文名称被忽略", not migrate.VERSION_RE.match("007_中文.sql"))

    print("\n== 5. 临时目录里的重复版本检测 ==")
    original = migrate.MIGRATIONS_DIR
    try:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "001_first.sql").write_text("SELECT 1;")
            (d / "001_second.sql").write_text("SELECT 2;")
            migrate.MIGRATIONS_DIR = d
            try:
                migrate.discover()
                check("重复版本号被拒绝", False, "没有抛异常")
            except RuntimeError as e:
                check("重复版本号被拒绝", True, str(e))
    finally:
        migrate.MIGRATIONS_DIR = original

    print("\n== 6. dev.py 已切换到迁移工具 ==")
    dev_src = (ROOT / "scripts" / "dev.py").read_text(encoding="utf-8")
    check("调用 migrate.py", "migrate.py" in dev_src)
    check("移除旧的表存在判断",
          "def table_exists(name: str) -> bool" not in dev_src)

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
