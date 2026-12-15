"""备份工具离线测试：校验和、文件发现、危险操作的确认门槛。

不执行 pg_dump / psql，不连数据库。
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("backup_tool", ROOT / "scripts" / "backup.py")
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)  # type: ignore[union-attr]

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
    print("== 1. 备份校验 ==")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        f = d / "rag_20260101_000000.sql.gz"
        content = b"-- pg dump\nSET statement_timeout = 0;\nCREATE TABLE x (id int);\n"
        with gzip.open(f, "wb") as fh:
            fh.write(content)
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        (f.with_suffix(f.suffix + ".sha256")).write_text(digest + "\n", encoding="ascii")

        check("完整备份校验通过", backup.cmd_verify(f) == 0)

        # 篡改一个字节
        raw = bytearray(f.read_bytes())
        raw[-1] ^= 0xFF
        f.write_bytes(bytes(raw))
        check("篡改备份被拒", backup.cmd_verify(f) == 1)

        # 缺校验文件
        f.with_suffix(f.suffix + ".sha256").unlink()
        check("缺校验文件被拒", backup.cmd_verify(f) == 1)

        # 不存在的路径
        check("不存在的文件被拒", backup.cmd_verify(d / "nope.gz") == 1)

    print("\n== 2. 恢复确认门槛 ==")
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        f = d / "rag_backup.sql.gz"
        f.write_bytes(b"not a real gzip")
        # 没 --yes 时必须先拦下，且不会走到 psql
        check("无 --yes 拒绝恢复", backup.cmd_restore(f, yes=False) == 1)
        # 校验不过时即使 --yes 也拒绝
        check("校验失败拒绝恢复", backup.cmd_restore(f, yes=True) == 1)

    print("\n== 3. 备份目录配置 ==")
    check("备份目录是 backups", backup.BACKUP_DIR.name == "backups")
    check("目录在项目根下", backup.BACKUP_DIR.parent == ROOT)
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    check("backups 被 git 忽略", "backups/" in gitignore)

    print("\n== 4. 恢复使用校验 ==")
    src = (ROOT / "scripts" / "backup.py").read_text(encoding="utf-8")
    check("恢复前先校验", "cmd_verify(path) != 0" in src)
    check("psql 开启 ON_ERROR_STOP", "ON_ERROR_STOP=1" in src)
    check("pg_dump 带 --clean", "--clean" in src)
    check("口令走环境变量而非命令行", "PGPASSWORD" in src)

    print("\n" + "=" * 56)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 56)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
