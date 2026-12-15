"""一键拉取执行：拉代码 -> 自举环境 -> 启停服务。

把「git clone/pull + 建虚拟环境 + 装依赖 + 重启服务」合成一条命令，
复用 scripts/dev.py 做实际启停，不重复实现服务逻辑。

子命令：
    init        首次部署：从远端 clone 到目标目录，自举环境，启动服务
    update      日常更新：拉取最新代码，依赖有变化才重装，平滑重启
    bootstrap   只自举环境（建 venv + 按 requirements 指纹装依赖），不拉代码不启动
    dev <动作>  透传 dev.py 的 start/stop/status/logs/doctor/db/run

常用：
    python scripts/deploy.py init --repo https://YOUR_HOST/YOU/rag.git --dir /opt/rag
    python scripts/deploy.py update                 # 本地：拉代码+自举+重启
    python scripts/deploy.py update --no-start      # 只拉代码+自举，不启服务（验证/CI）
    python scripts/deploy.py bootstrap              # 新机器只装环境
    python scripts/deploy.py dev status

设计要点：
- 跨平台：Windows 用 .venv/Scripts/python.exe，Linux/macOS 用 .venv/bin/python
- 幂等：requirements.txt 内容指纹不变则跳过 pip install
- 安全：update 遇到本地未提交改动默认拒绝；--force 会先 git stash 再拉，不丢数据
- 降级：目标目录没有 git 仓库时，update 跳过拉取，仅自举+启动（本地一键运行）
- 所有子命令都调用目标目录里的 dev.py，保证跑的是拉取后的最新代码
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parents[1]
DEV_SCRIPT = Path("scripts") / "dev.py"
REQ_FILE = "requirements.txt"
HASH_FILE = ".venv/.req-hash"


# ---------- 基础工具 ----------

def say(step: str, msg: str) -> None:
    print(f"[{step}] {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"✗ {msg}", flush=True)
    raise SystemExit(1)


def run(cmd: list[str], cwd: Path | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    """统一执行命令：捕获输出、强制 utf-8 容错、兼容 Windows GBK。"""
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def need_git() -> None:
    if shutil.which("git") is None:
        fail("找不到 git 命令。请先安装 Git 并确保它在 PATH 里")


# ---------- 环境自举 ----------

def venv_python(root: Path) -> Path | None:
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        p = root / rel
        if p.exists():
            return p
    return None


def ensure_venv(root: Path) -> Path:
    """返回虚拟环境 python 路径，不存在则创建。"""
    py = venv_python(root)
    if py:
        say("venv", f"已存在 {py.relative_to(root)}")
        return py

    say("venv", "创建虚拟环境 .venv …")
    base = sys.executable
    result = run([base, "-m", "venv", str(root / ".venv")], cwd=root, timeout=300)
    if result.returncode != 0:
        fail(f"创建 venv 失败：{(result.stderr or result.stdout).strip()[:400]}")

    py = venv_python(root)
    if py is None:
        fail("venv 创建完成但找不到 python 解释器")
    say("venv", f"已创建 {py.relative_to(root)}")
    return py


def current_hash(root: Path) -> str | None:
    req = root / REQ_FILE
    if not req.exists():
        return None
    return hashlib.sha256(req.read_bytes()).hexdigest()


def stored_hash(root: Path) -> str | None:
    marker = root / HASH_FILE
    if not marker.exists():
        return None
    return marker.read_text(encoding="utf-8", errors="replace").strip() or None


def ensure_deps(root: Path, py: Path) -> None:
    """requirements.txt 指纹变化时才装依赖，装成功写入指纹。"""
    digest = current_hash(root)
    if digest is None:
        say("deps", f"没有 {REQ_FILE}，跳过依赖安装")
        return

    if digest == stored_hash(root):
        say("deps", "依赖指纹未变，跳过安装（如需强制：删除 .venv/.req-hash）")
        return

    say("deps", "安装依赖（指纹变化或首次）…")
    result = run([str(py), "-m", "pip", "install", "-r", REQ_FILE], cwd=root, timeout=1800)
    if result.returncode != 0:
        fail(f"pip install 失败：{(result.stderr or result.stdout).strip()[-600:]}")

    marker = root / HASH_FILE
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(digest, encoding="utf-8")
    say("deps", "依赖安装完成，指纹已记录")


def bootstrap(root: Path) -> Path:
    """建 venv + 装依赖，返回 venv python 路径。"""
    py = ensure_venv(root)
    ensure_deps(root, py)
    return py


# ---------- git 操作 ----------

def is_git_repo(root: Path) -> bool:
    if not (root / ".git").exists():
        return False
    result = run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root)
    return result.returncode == 0 and result.stdout.strip() == "true"


def git_head(root: Path) -> str:
    result = run(["git", "rev-parse", "--short", "HEAD"], cwd=root)
    return result.stdout.strip() if result.returncode == 0 else "(无 HEAD)"


def git_dirty(root: Path) -> bool:
    result = run(["git", "status", "--porcelain"], cwd=root)
    return result.returncode == 0 and bool(result.stdout.strip())


def cmd_init(args: argparse.Namespace) -> None:
    """首次部署：clone -> bootstrap -> start。"""
    need_git()
    root: Path = args.dir.resolve()
    repo = args.repo

    if not repo:
        fail("init 需要 --repo <git 地址>")

    if root.exists() and any(root.iterdir()):
        if is_git_repo(root):
            fail(f"目录已是 git 仓库：{root}\n  更新请用：deploy.py update --dir {root}")
        fail(f"目标目录非空且不是 git 仓库：{root}\n  换一个空目录，或手动移走现有内容")

    root.parent.mkdir(parents=True, exist_ok=True)
    say("git", f"克隆 {repo} -> {root}")
    cmd = ["git", "clone"]
    if args.branch:
        cmd += ["--branch", args.branch]
    cmd += [repo, str(root)]
    result = run(cmd, cwd=root.parent, timeout=600)
    if result.returncode != 0:
        fail(f"git clone 失败：{(result.stderr or result.stdout).strip()[-600:]}")

    say("git", f"已克隆，HEAD={git_head(root)}")
    py = bootstrap(root)

    if args.no_start:
        say("done", f"部署完成（未启动）。启动：python {DEV_SCRIPT} start（目录 {root}）")
        return
    call_dev(root, py, "start")


def cmd_update(args: argparse.Namespace) -> None:
    """拉取 -> bootstrap -> 重启。无 git 仓库时降级为仅 bootstrap+启动。"""
    root: Path = args.dir.resolve()
    if not root.exists():
        fail(f"目录不存在：{root}\n  首次部署用：deploy.py init --repo <地址> --dir {root}")

    has_git = is_git_repo(root)
    if not has_git:
        say("git", "未检测到 git 仓库，跳过拉取（本地一键模式）")

    # 1) 拉代码。放在停服务之前：拒绝拉取或拉取失败时，旧服务保持运行不中断
    stashed = False
    if has_git:
        need_git()
        old_head = git_head(root)
        if git_dirty(root):
            if not args.force:
                fail("本地有未提交改动，拒绝拉取（当前服务未受影响）。\n"
                     "  处理后重试，或加 --force 自动 git stash（拉完可 git stash pop 恢复）")
            say("git", "检测到本地改动，先 git stash 保存 …")
            st = run(["git", "stash", "push", "-m", f"deploy-auto-{int(time.time())}"], cwd=root)
            if st.returncode != 0:
                fail(f"git stash 失败：{(st.stderr or st.stdout).strip()[:400]}")
            stashed = True

        say("git", f"拉取最新代码（当前 HEAD={old_head}）…")
        pull = run(["git", "pull", "--ff-only"], cwd=root, timeout=300)
        if pull.returncode != 0:
            fail(f"git pull 失败（当前服务未受影响）：{(pull.stderr or pull.stdout).strip()[-600:]}\n"
                 "  常见原因：远端有你本地没有的提交（需先 rebase/merge），或网络不通")
        say("git", f"拉取完成，HEAD={git_head(root)}")
        if stashed:
            say("git", "本地改动已 stash 保存，需要时执行：git stash pop")

    # 2) 停旧服务：拉取成功后再停，避免旧代码占端口，也让 pip 升级依赖不冲突
    py = venv_python(root) or sys.executable
    if not args.no_start:
        say("service", "停止旧服务 …")
        call_dev(root, py, "stop", check=False)

    # 3) 自举环境（dev.py 本身若被拉取更新，这里用的是最新代码）
    py = bootstrap(root)

    if args.no_start:
        say("done", "更新完成（未启动）。手动启动：python scripts/deploy.py dev start")
        return

    # 4) 启动新服务：前台模式更可靠（窗口关掉即停，不受宿主回收进程树影响）
    call_dev(root, py, "run" if args.foreground else "start")


def cmd_bootstrap(args: argparse.Namespace) -> None:
    root: Path = args.dir.resolve()
    if not root.exists():
        fail(f"目录不存在：{root}")
    py = bootstrap(root)
    say("done", f"环境就绪：{py}")


def cmd_dev(args: argparse.Namespace) -> None:
    """透传 dev.py 子命令。"""
    root: Path = args.dir.resolve()
    py = venv_python(root) or sys.executable
    call_dev(root, py, args.action, check=True)


def call_dev(root: Path, py: Path, action: str, check: bool = True) -> None:
    """调用目标目录里的 dev.py，保证执行的是拉取后的最新代码。"""
    script = root / DEV_SCRIPT
    if not script.exists():
        msg = f"找不到 {script}，目录可能不是完整的项目副本"
        if check:
            fail(msg)
        say("service", msg + "，跳过")
        return

    say("service", f"dev.py {action}")
    if action == "run":
        # 前台服务要一直活着：不能捕获输出，更不能设超时把服务掐掉
        result = subprocess.run([str(py), str(script), action], cwd=str(root), check=False)
        if result.returncode != 0 and check:
            fail(f"dev.py {action} 失败（exit={result.returncode}）")
        return
    result = run([str(py), str(script), action], cwd=root, timeout=180)
    # dev.py 的输出直接回显，方便看到启动/状态细节
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.returncode != 0:
        if check:
            fail(f"dev.py {action} 失败（exit={result.returncode}）：{(result.stderr or '').strip()[-400:]}")
        say("service", f"dev.py {action} 返回 {result.returncode}（已忽略）")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="一键拉取执行：拉代码 -> 自举环境 -> 启停服务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  deploy.py init --repo https://host/you/rag.git --dir /opt/rag\n"
               "  deploy.py update --no-start\n"
               "  deploy.py dev status",
    )
    sub = p.add_subparsers(dest="command", required=True)

    pi = sub.add_parser("init", help="首次部署：clone + 自举 + 启动")
    pi.add_argument("--repo", help="git 仓库地址（必填）")
    pi.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"目标目录（默认 {DEFAULT_DIR}）")
    pi.add_argument("--branch", help="指定分支（默认远端默认分支）")
    pi.add_argument("--no-start", action="store_true", help="只部署不启动")
    pi.set_defaults(func=cmd_init)

    pu = sub.add_parser("update", help="拉取 + 自举 + 平滑重启（无 git 仓库则仅自举+启动）")
    pu.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"项目目录（默认 {DEFAULT_DIR}）")
    pu.add_argument("--no-start", action="store_true", help="只拉取+自举，不启服务")
    pu.add_argument("--force", action="store_true", help="本地有改动时先 git stash 再拉")
    pu.add_argument("--foreground", action="store_true", help="前台运行服务（窗口关闭即停，最可靠）")
    pu.set_defaults(func=cmd_update)

    pb = sub.add_parser("bootstrap", help="只自举环境（venv + pip），不拉代码不启动")
    pb.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"项目目录（默认 {DEFAULT_DIR}）")
    pb.set_defaults(func=cmd_bootstrap)

    pd = sub.add_parser("dev", help="透传 dev.py：start/stop/status/logs/doctor/db/run")
    pd.add_argument("action", help="dev.py 子命令")
    pd.add_argument("--dir", type=Path, default=DEFAULT_DIR, help=f"项目目录（默认 {DEFAULT_DIR}）")
    pd.set_defaults(func=cmd_dev)

    return p


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args()
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
