"""PostgreSQL 备份与恢复。

企业级要求：能 backups，更要能**恢复**。只做备份不验证恢复等于没备份。

用法：
    python scripts/backup.py create              # 生成备份
    python scripts/backup.py list                # 列出备份
    python scripts/backup.py verify <文件>        # 校验备份文件完整性
    python scripts/backup.py restore <文件>       # 恢复到当前数据库（危险，需 --yes）
    python scripts/backup.py restore <文件> --yes

存储位置：backups/（已加入 .gitignore，避免把数据传上版本库）
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402

BACKUP_DIR = ROOT / "backups"


def _pg_env() -> dict:
    """给 pg_dump / pg_restore 用的环境变量，避免口令出现在命令行。"""
    env = os.environ.copy()
    dsn = settings.database_url or settings.dsn
    env["PGPASSWORD"] = settings.postgres_password
    return env


def _conn_args() -> list[str]:
    """构造 psql 连接参数。本地容器用 localhost，远程走 DATABASE_URL。"""
    dsn = settings.database_url or settings.dsn
    # pg_dump 直接吃 DATABASE_URL，最省事
    return ["--dbname", dsn]


def _container_exec() -> list[str] | None:
    """若能访问 docker 容器，优先用容器内的 pg_dump（版本与服务端一致）。"""
    try:
        r = subprocess.run(
            ["docker", "ps", "--filter", "name=rag-postgres", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=5,
        )
        if "rag-postgres" in r.stdout:
            return ["docker", "exec", "-i", "rag-postgres"]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def cmd_create() -> int:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = BACKUP_DIR / f"rag_{ts}.sql.gz"
    tmp = out.with_suffix(".tmp")

    prefix = _container_exec()
    if prefix:
        cmd = prefix + ["pg_dump", "-U", settings.postgres_user, "-d", settings.postgres_db,
                        "--no-owner", "--no-privileges", "--clean", "--if-exists"]
    else:
        cmd = ["pg_dump", *_conn_args(), "--no-owner", "--no-privileges",
               "--clean", "--if-exists"]

    print(f"备份中：{out.name}")
    print(f"  工具：{'容器内 pg_dump' if prefix else '本地 pg_dump'}")
    started = time.perf_counter()
    try:
        with tmp.open("wb") as fh:
            gz = gzip.GzipFile(fileobj=fh, mode="wb", compresslevel=6)
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=_pg_env())
            # 边读边压缩，避免大库占满内存
            assert proc.stdout is not None
            while chunk := proc.stdout.read(64 * 1024):
                gz.write(chunk)
            gz.close()
            err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
            rc = proc.wait()
        if rc != 0:
            tmp.unlink(missing_ok=True)
            print(f"[ERROR] pg_dump 失败：{err[-500:]}", file=sys.stderr)
            return 1
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        print(f"[ERROR] 无法执行 pg_dump：{exc}", file=sys.stderr)
        return 1

    os.replace(tmp, out)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    (out.with_suffix(out.suffix + ".sha256")).write_text(digest + "\n", encoding="ascii")

    secs = time.perf_counter() - started
    print(f"  完成：{out.stat().st_size / 1024:.1f} KB，耗时 {secs:.1f}s")
    print(f"  校验和：{digest[:16]}…")
    print(f"  校验文件：{out.name}.sha256")
    return 0


def cmd_list() -> int:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(BACKUP_DIR.glob("rag_*.sql.gz"), reverse=True)
    if not files:
        print("还没有备份。先跑 scripts/backup.py create")
        return 0
    print(f"{'文件':<30}{'大小':>12}{'时间':>22}  校验")
    print("-" * 72)
    for f in files:
        sha = f.with_suffix(f.suffix + ".sha256")
        verified = "未知"
        if sha.exists():
            expected = sha.read_text(encoding="ascii").strip()
            actual = hashlib.sha256(f.read_bytes()).hexdigest()
            verified = "OK" if expected == actual else "!! 不匹配"
        mtime = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{f.name:<30}{f.stat().st_size / 1024:>10.1f}KB{mtime:>22}  {verified}")
    return 0


def cmd_verify(path: Path) -> int:
    if not path.exists():
        print(f"[ERROR] 文件不存在：{path}", file=sys.stderr)
        return 1
    sha = path.with_suffix(path.suffix + ".sha256")
    if not sha.exists():
        print(f"[ERROR] 缺少校验文件：{sha}", file=sys.stderr)
        return 1
    expected = sha.read_text(encoding="ascii").strip()
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        print(f"[FAIL] 校验和不匹配：期望 {expected[:16]}… 实际 {actual[:16]}…")
        return 1
    print(f"[OK] 校验通过：{path.name}")
    # 再验证 gzip 能解开、SQL 不是空的
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)
        if "CREATE TABLE" not in head and "SET " not in head:
            print("[WARN] 备份内容看起来不像 pg_dump 输出，请人工确认")
        else:
            print("[OK] gzip 可正常解压")
    except OSError as exc:
        print(f"[FAIL] gzip 解压失败：{exc}")
        return 1
    return 0


def cmd_restore(path: Path, yes: bool) -> int:
    if not path.exists():
        print(f"[ERROR] 文件不存在：{path}", file=sys.stderr)
        return 1
    if cmd_verify(path) != 0:
        print("[ERROR] 校验失败，拒绝恢复", file=sys.stderr)
        return 1
    if not yes:
        print("⚠️  此操作会覆盖当前数据库全部数据（--clean --if-exists）。")
        print("    确认无误后加 --yes 重新执行。")
        return 1

    prefix = _container_exec()
    if prefix:
        cmd = prefix + ["psql", "-U", settings.postgres_user, "-d", settings.postgres_db,
                        "-v", "ON_ERROR_STOP=1", "-q"]
    else:
        cmd = ["psql", *_conn_args(), "-v", "ON_ERROR_STOP=1", "-q"]

    print(f"恢复中：{path.name}（这会覆盖现有数据）")
    started = time.perf_counter()
    try:
        with gzip.open(path, "rb") as fh:
            proc = subprocess.run(cmd, stdin=fh, capture_output=True, env=_pg_env())
    except OSError as exc:
        print(f"[ERROR] 恢复失败：{exc}", file=sys.stderr)
        return 1
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        print(f"[ERROR] psql 恢复失败：{err[-800:]}", file=sys.stderr)
        return 1
    print(f"恢复完成，耗时 {time.perf_counter() - started:.1f}s")
    print("建议接着跑：python scripts/migrate.py status")
    print("说明：备份里包含 schema_migrations 表，恢复后版本记录也一起回到备份时的状态。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="数据库备份与恢复")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("create", help="创建备份")
    sub.add_parser("list", help="列出备份")
    v = sub.add_parser("verify", help="校验备份")
    v.add_argument("file", type=Path)
    r = sub.add_parser("restore", help="恢复备份（危险）")
    r.add_argument("file", type=Path)
    r.add_argument("--yes", action="store_true", help="确认覆盖当前数据库")
    args = ap.parse_args()

    if args.cmd == "create":
        return cmd_create()
    if args.cmd == "list":
        return cmd_list()
    if args.cmd == "verify":
        return cmd_verify(args.file)
    return cmd_restore(args.file, args.yes)


if __name__ == "__main__":
    sys.exit(main())
