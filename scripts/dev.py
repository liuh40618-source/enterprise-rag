"""一键启动 / 停止本地开发环境。

    python scripts/dev.py start     # 检查依赖 -> 迁移 -> 起 API + worker -> 打开浏览器
    python scripts/dev.py stop      # 停掉本脚本启动的进程
    python scripts/dev.py status    # 看各组件状态
    python scripts/dev.py logs      # 跟踪日志

设计前提：Docker 只跑 PostgreSQL(pgvector)，Ollama 和 FastAPI 跑本机。
不修改 .env，用环境变量覆盖 docker 主机名。
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUN_DIR = ROOT / ".run"
LOG_DIR = ROOT / "logs"
API_PORT = 8000
OLLAMA_PORT = 11434
PG_CONTAINER = "rag-postgres"
PG_USER = "rag"
PG_DB = "rag"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# ---------- 基础工具 ----------

def say(step: str, msg: str) -> None:
    print(f"[{step}] {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"✗ {msg}", flush=True)
    raise SystemExit(1)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    # Windows 的 tasklist / docker 输出可能是 GBK，强制 errors=replace 避免解码崩溃
    kwargs.setdefault("text", True)
    kwargs.setdefault("errors", "replace")
    return subprocess.run(cmd, capture_output=True, **kwargs)


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.6)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        import httpx

        # trust_env=False：本机请求不能被系统代理（127.0.0.1:xxxx）劫持
        return httpx.get(url, timeout=timeout, trust_env=False).status_code == 200
    except Exception:  # noqa: BLE001
        return False


def python_exe() -> str:
    for candidate in (ROOT / ".venv" / "Scripts" / "python.exe", ROOT / ".venv" / "bin" / "python"):
        if candidate.exists():
            return str(candidate)
    fail("找不到 .venv，请先创建虚拟环境并安装 requirements.txt")
    return ""


def load_dotenv() -> dict[str, str]:
    env_path = ROOT / ".env"
    example = ROOT / ".env.example"
    if not env_path.exists():
        if not example.exists():
            fail("缺少 .env 和 .env.example")
        shutil.copyfile(example, env_path)
        say("env", "已从 .env.example 生成 .env，记得填 LLM_API_KEY")
    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def project_env() -> dict[str, str]:
    env = os.environ.copy()
    dotenv = load_dotenv()
    env.update(dotenv)
    # 本机跑必须覆盖成 localhost，不能沿用容器内的服务名；口令只从 .env 取
    db_password = dotenv.get("POSTGRES_PASSWORD") or "rag123"
    db_port = dotenv.get("POSTGRES_PORT") or "5432"
    env["DATABASE_URL"] = f"postgresql://{PG_USER}:{db_password}@localhost:{db_port}/{PG_DB}"
    env["OLLAMA_BASE_URL"] = f"http://localhost:{OLLAMA_PORT}"
    env["UPLOAD_DIR"] = str(ROOT / "uploads")
    # 保留系统代理给外网 LLM / 外呼平台用，只让本机地址绕过代理。
    # 直接 pop 代理会让 api.deepseek.com 走直连，网络波动时容易 ConnectError。
    env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    env["no_proxy"] = env["NO_PROXY"]
    return env


def read_pid(name: str) -> int | None:
    path = RUN_DIR / f"{name}.pid"
    if not path.exists():
        return None
    try:
        return int(path.read_text().strip())
    except ValueError:
        return None


def remove_pid(name: str) -> None:
    """删除 pid 文件；兼容会拦截 Path.unlink 的宿主安全策略。"""
    path = RUN_DIR / f"{name}.pid"
    if not path.exists():
        return
    try:
        path.unlink()
    except OSError:
        pass


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # CSV + /NH 输出与系统语言无关，第一列是映像名，第二列是 PID
        out = run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"]).stdout or ""
        return f'"{pid}"' in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def log_tail(name: str, lines: int = 30) -> str:
    """读进程日志尾部；启动失败时直接给出可读线索，不再只说「看日志」。"""
    path = LOG_DIR / f"{name}.log"
    if not path.exists():
        return "(未生成日志)"
    text = path.read_text(encoding="utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def assert_processes_alive(processes: list[tuple[str, int]], stage: str) -> None:
    """启动阶段发现进程提前退出就立刻失败，避免误报「服务已启动」。"""
    dead = [(name, pid) for name, pid in processes if not pid_alive(pid)]
    if not dead:
        return
    detail = "\n".join(
        f"{name} pid={pid} 已退出；日志尾部：\n{log_tail(name)}"
        for name, pid in dead
    )
    fail(
        f"{stage}进程退出：\n{detail}\n"
        "如果在 IDE/受限终端里启动后立刻退出，改用前台模式："
        "python scripts/dev.py run"
    )


# ---------- 依赖检查 ----------

def docker_engine_ready(timeout: float = 10.0) -> bool:
    """docker info 在 Desktop 没起来时会一直等命名管道，必须加超时。"""
    try:
        return run(["docker", "info"], timeout=timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def docker_desktop_running() -> bool:
    """区分「Desktop 没启动」和「Desktop 起来了但引擎还在转」。"""
    try:
        result = run(["docker", "desktop", "status"], timeout=10)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and "running" in (result.stdout or "").lower()


def ensure_postgres() -> None:
    if shutil.which("docker") is None:
        fail("找不到 docker 命令，请安装 Docker Desktop 后重试")

    if not docker_engine_ready():
        if docker_desktop_running():
            fail(
                "Docker Desktop 在运行，但 Linux 引擎还没就绪。\n"
                "  等托盘图标变成 Running 再重试；一直不动就 docker desktop restart。"
            )
        fail(
            "Docker Desktop 没有运行。\n"
            "  先执行：docker desktop start\n"
            "  或从开始菜单打开 Docker Desktop，等托盘图标显示 Running 后重试。"
        )

    inspect = run(["docker", "inspect", "-f", "{{.State.Running}}", PG_CONTAINER])
    if inspect.returncode == 0 and inspect.stdout.strip() == "true":
        say("pg", f"{PG_CONTAINER} 已在运行")
        return

    if inspect.returncode == 0:
        # 容器已存在但停了：直接 start，避免 compose 重建时容器名冲突
        say("pg", f"启动已有容器 {PG_CONTAINER}…")
        result = run(["docker", "start", PG_CONTAINER])
    else:
        say("pg", f"创建并启动 {PG_CONTAINER}…")
        result = run(["docker", "compose", "up", "-d", "postgres"], cwd=str(ROOT))
    if result.returncode != 0:
        fail(f"启动 PostgreSQL 失败：{(result.stderr or result.stdout).strip()[:300]}")

    for _ in range(30):
        if run(["docker", "exec", PG_CONTAINER, "pg_isready", "-U", PG_USER]).returncode == 0:
            say("pg", "PostgreSQL 就绪")
            return
        time.sleep(1)
    fail("PostgreSQL 启动超时")


def ensure_ollama() -> None:
    if http_ok(f"http://localhost:{OLLAMA_PORT}/api/tags"):
        say("ollama", "已在运行")
        return

    exe = shutil.which("ollama") or shutil.which("ollama.exe")
    if exe is None:
        fail("找不到 ollama 命令。请先安装 Ollama，或把 OLLAMA_BASE_URL 指向远程服务")

    say("ollama", "启动 ollama serve（已清代理）…")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / "ollama.log", "ab")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    proc = subprocess.Popen(
        [exe, "serve"], cwd=str(ROOT), env=project_env(),
        stdout=log, stderr=subprocess.STDOUT, **kwargs,
    )
    (RUN_DIR / "ollama.pid").write_text(str(proc.pid))

    for _ in range(40):
        if http_ok(f"http://localhost:{OLLAMA_PORT}/api/tags", timeout=1.0):
            say("ollama", "就绪")
            return
        time.sleep(1)
    fail("Ollama 启动超时，看 logs/ollama.log")


def ensure_model() -> None:
    import httpx

    model = load_dotenv().get("EMBEDDING_MODEL", "bge-m3")
    try:
        tags = httpx.get(
            f"http://localhost:{OLLAMA_PORT}/api/tags", timeout=5, trust_env=False
        ).json()
    except Exception as exc:  # noqa: BLE001
        fail(f"读取 Ollama 模型列表失败：{exc}")
    names = [m.get("name", "") for m in tags.get("models", [])]
    if any(n.split(":")[0] == model for n in names):
        say("model", f"{model} 已就绪")
        return

    say("model", f"拉取 {model}（首次约 1.2GB，耐心等）…")
    result = run(["ollama", "pull", model], cwd=str(ROOT), env=project_env())
    if result.returncode != 0:
        fail(f"拉取模型失败：{result.stderr.strip()[:300]}")
    say("model", f"{model} 拉取完成")


def ensure_schema() -> None:
    """统一走版本化迁移，不再用'表是否存在'判断。

    旧机制的问题：表存在但结构落后时检测不到，也没有版本记录。
    migrate.py 会自动 baseline 存量库，然后从第一个未应用的版本执行。
    """
    say("db", "检查数据库迁移…")
    PY = ROOT / ".venv" / "Scripts" / "python.exe"
    if not PY.exists():
        PY = ROOT / ".venv" / "bin" / "python"
    result = subprocess.run(
        [str(PY), str(ROOT / "scripts" / "migrate.py"), "up"],
        cwd=str(ROOT), env=project_env(), capture_output=True, text=True,
    )
    if result.returncode != 0:
        fail(f"数据库迁移失败：{(result.stderr or result.stdout)[-400:]}")
    for line in result.stdout.splitlines():
        if line.strip():
            print(f"    {line}")
    say("db", "表结构已就绪")


# ---------- 进程管理 ----------

def spawn(name: str, args: list[str]) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    # 子进程继承这个句柄，Popen 之后父进程这份必须关掉，否则脚本常驻时会泄漏 fd
    log = open(LOG_DIR / f"{name}.log", "ab")
    common = dict(cwd=str(ROOT), env=project_env(), stdout=log, stderr=subprocess.STDOUT)
    try:
        if os.name == "nt":
            # DETACHED_PROCESS 让子进程脱离控制台，脚本退出后服务继续跑。
            # BREAKAWAY_FROM_JOB 是锦上添花：宿主把本脚本放进 Job 时（IDE/CI）能再逃一层，
            # 不支持就降级，不能让启动直接失败。
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            try:
                proc = subprocess.Popen(
                    args, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **common
                )
            except OSError:
                proc = subprocess.Popen(args, creationflags=flags, **common)
        else:
            proc = subprocess.Popen(args, start_new_session=True, **common)
    finally:
        log.close()
    (RUN_DIR / f"{name}.pid").write_text(str(proc.pid))
    return proc.pid


def start() -> None:
    RUN_DIR.mkdir(parents=True, exist_ok=True)

    if http_ok(f"http://127.0.0.1:{API_PORT}/health"):
        say("api", "服务已在运行，直接复用")
        print(f"\n✓ http://localhost:{API_PORT}/")
        return
    if port_open(API_PORT):
        fail(f"端口 {API_PORT} 被其他程序占用，先执行 python scripts/dev.py stop 或手动释放")

    ensure_postgres()
    ensure_ollama()
    ensure_model()
    ensure_schema()

    py = python_exe()
    api_pid = spawn("api", [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(API_PORT)])
    say("api", f"启动中 pid={api_pid}")

    worker_pid = spawn("worker", [py, "-m", "app.worker"])
    say("worker", f"启动中 pid={worker_pid}")

    processes = [("api", api_pid), ("worker", worker_pid)]
    for _ in range(60):
        if http_ok(f"http://127.0.0.1:{API_PORT}/health", timeout=1.0):
            break
        assert_processes_alive(processes, "启动中")
        time.sleep(1)
    else:
        fail("API 启动超时，看 logs/api.log")

    # 探针可能撞上「刚启动还没退出」的窗口，退出前再复检一次。
    assert_processes_alive(processes, "启动后复检")
    time.sleep(2)
    assert_processes_alive(processes, "启动后复检")

    print()
    print(f"✓ 服务已启动：http://localhost:{API_PORT}/")
    print(f"  API 文档：  http://localhost:{API_PORT}/docs")
    print("  日志：      logs/api.log  logs/worker.log")
    print("  停止：      python scripts/dev.py stop")
    print("  提示：      若宿主回收后台进程，改用 python scripts/dev.py run 前台常驻")
    print()
    webbrowser.open(f"http://localhost:{API_PORT}/")


def stop() -> None:
    stopped = 0
    for name in ("api", "worker", "ollama"):
        pid = read_pid(name)
        if pid is None or not pid_alive(pid):
            remove_pid(name)
            continue
        if os.name == "nt":
            run(["taskkill", "/F", "/T", "/PID", str(pid)])
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except OSError:
                pass
        remove_pid(name)
        say("stop", f"{name} 已停止 (pid={pid})")
        stopped += 1
    if stopped == 0:
        say("stop", "没有本脚本启动的进程在运行")
    else:
        print("\n提示：PostgreSQL 容器仍在运行，需要的话执行 docker compose stop postgres")


def status() -> None:
    rows = [
        ("PostgreSQL", run(["docker", "inspect", "-f", "{{.State.Running}}", PG_CONTAINER]).stdout.strip() == "true"),
        ("Ollama", http_ok(f"http://localhost:{OLLAMA_PORT}/api/tags")),
        ("API", http_ok(f"http://127.0.0.1:{API_PORT}/health")),
        ("Worker", bool((pid := read_pid("worker")) and pid_alive(pid))),
    ]
    for name, ok in rows:
        print(f"  {'✓' if ok else '✗'} {name}")
    if http_ok(f"http://127.0.0.1:{API_PORT}/health"):
        print(f"\n  http://localhost:{API_PORT}/")


def logs() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    files = [LOG_DIR / "api.log", LOG_DIR / "worker.log"]
    print(f"跟踪 {'  '.join(str(f) for f in files)}，Ctrl+C 退出\n")
    handles = [f.open("r", encoding="utf-8", errors="replace") for f in files]
    for fh in handles:
        fh.seek(0, os.SEEK_END)
    try:
        while True:
            for fh in handles:
                line = fh.readline()
                if line:
                    print(line.rstrip())
            time.sleep(0.4)
    except KeyboardInterrupt:
        pass


def run_foreground() -> None:
    """前台模式：依赖就绪后把 API 和 Worker 挂在本终端，Ctrl+C 一起停。

    守护模式（start）靠子进程脱离控制台存活，遇到会回收进程树的宿主
    （部分 IDE 终端、CI）就活不下来；run 用阻塞方式绕开这个问题。
    """
    ensure_postgres()
    ensure_ollama()
    ensure_model()
    ensure_schema()

    if port_open(API_PORT):
        fail(f"端口 {API_PORT} 已被占用。先 python scripts/dev.py stop，或换 API_PORT 再试")

    py = python_exe()
    api = subprocess.Popen(
        [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(API_PORT)],
        cwd=str(ROOT), env=project_env(),
    )
    worker = subprocess.Popen([py, "-m", "app.worker"], cwd=str(ROOT), env=project_env())

    # 照样落 pid 文件，这样另一个终端跑 status / stop 也能看见并停掉
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    (RUN_DIR / "api.pid").write_text(str(api.pid))
    (RUN_DIR / "worker.pid").write_text(str(worker.pid))

    for _ in range(60):
        if http_ok(f"http://127.0.0.1:{API_PORT}/health", timeout=1.0):
            break
        time.sleep(1)
    print(f"\n✓ 前台运行中：http://localhost:{API_PORT}/   Ctrl+C 停止\n", flush=True)

    try:
        # 任一进程退出就收工，避免留个瘸腿服务
        while api.poll() is None and worker.poll() is None:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[run] 收到 Ctrl+C，正在停止…", flush=True)
    finally:
        for p in (api, worker):
            if p.poll() is None:
                p.terminate()
        for p in (api, worker):
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
        for name in ("api", "worker"):
            remove_pid(name)
        print("[run] 已停止", flush=True)


def db_only() -> None:
    """只起 PostgreSQL，不碰 API/worker。

    不要在 Docker Desktop 界面里对 pgvector 镜像点 Run —— 裸镜像没有
    POSTGRES_PASSWORD，PostgreSQL 首次初始化会直接退出（Exited 1），
    而且 5432 已经被 rag-postgres 占用，再起一个必然冲突。
    """
    ensure_postgres()
    print(
        f"\n✓ 数据库就绪\n"
        f"  容器：{PG_CONTAINER}\n"
        f"  连接：postgresql://{PG_USER}:***@localhost:5432/{PG_DB}"
    )


def doctor() -> None:
    """一条命令查清「为什么起不来」，每项都带下一步动作。"""
    problems = 0

    def ok(label: str, detail: str = "") -> None:
        print(f"  ✓ {label}" + (f" — {detail}" if detail else ""))

    def bad(label: str, hint: str) -> None:
        nonlocal problems
        problems += 1
        print(f"  ✗ {label}")
        for line in hint.splitlines():
            print(f"      {line}")

    print("Docker")
    if shutil.which("docker") is None:
        bad("docker 命令不存在", "安装 Docker Desktop")
    else:
        ok("docker 命令", run(["docker", "--version"]).stdout.strip())
        if docker_desktop_running():
            ok("Docker Desktop", "running")
        else:
            bad("Docker Desktop 没有运行", "docker desktop start")
        if docker_engine_ready():
            ok("Linux 引擎就绪")
        else:
            bad(
                "Linux 引擎没就绪",
                "等托盘图标变 Running；卡住就 docker desktop restart\n"
                "若日志里出现 wsl.exe Access is denied，是 WSL 被拦，检查杀软/组策略",
            )

    print("\n容器")
    inspect = run(["docker", "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", PG_CONTAINER])
    if inspect.returncode != 0:
        bad(f"{PG_CONTAINER} 不存在", "python scripts/dev.py start 会自动创建")
    elif inspect.stdout.split()[0] == "true":
        ok(PG_CONTAINER, "运行中")
    else:
        bad(f"{PG_CONTAINER} 已停止", "docker start rag-postgres")

    # 异常退出的容器会一直占着名字和磁盘，且容易和正式容器混淆
    listing = run(["docker", "ps", "-a", "--filter", "status=exited",
                   "--format", "{{.Names}}\t{{.Status}}"])
    for line in (listing.stdout or "").splitlines():
        name, _, status = line.partition("\t")
        if name and name != PG_CONTAINER and "Exited (0)" not in status:
            bad(f"残留异常容器 {name}", f"{status.strip()}\n清理：docker rm -f {name}")

    print("\n端口")
    for label, port in (("PostgreSQL", 5432), ("API", API_PORT), ("Ollama", OLLAMA_PORT)):
        busy = port_open(port)
        if label == "API":
            # API 端口占用分两种：自己起的服务，或别的程序
            if busy and http_ok(f"http://127.0.0.1:{API_PORT}/health"):
                ok(f"{label} :{port}", "本项目服务在跑")
            elif busy:
                bad(f"{label} :{port} 被其他程序占用", "python scripts/dev.py stop 或换 API_PORT")
            else:
                print(f"  · {label} :{port} 空闲")
        elif busy:
            ok(f"{label} :{port}", "监听中")
        else:
            bad(f"{label} :{port} 没监听", "python scripts/dev.py start")

    print("\nOllama")
    if http_ok(f"http://localhost:{OLLAMA_PORT}/api/tags"):
        ok("服务可达")
        # 查 API 而不是 ollama CLI：CLI 不一定在 PATH 里
        model = load_dotenv().get("EMBEDDING_MODEL", "bge-m3")
        try:
            import httpx

            tags = httpx.get(
                f"http://localhost:{OLLAMA_PORT}/api/tags", timeout=5, trust_env=False
            ).json()
            names = [m.get("name", "") for m in tags.get("models", [])]
        except Exception:  # noqa: BLE001
            names = []
        if any(n.split(":")[0] == model for n in names):
            ok(f"{model} 已就绪")
        else:
            bad(f"缺 {model} 模型", f"ollama pull {model}")
    else:
        bad("Ollama 不可达", "ollama serve")

    print("\n配置")
    env_file = ROOT / ".env"
    if env_file.exists():
        ok(".env 存在")
        text = env_file.read_text(encoding="utf-8", errors="replace")
        if "LLM_API_KEY=" in text and not re.search(r"LLM_API_KEY=\s*$", text, re.M):
            ok("LLM_API_KEY 已填")
        else:
            bad("LLM_API_KEY 为空", "编辑 .env 填上模型密钥")
    else:
        bad("没有 .env", "cp .env.example .env")

    print("\n进程")
    for name in ("api", "worker"):
        pid = read_pid(name)
        if pid and pid_alive(pid):
            ok(name, f"pid={pid}")
        else:
            print(f"  · {name} 未由本脚本启动")

    print()
    if problems:
        print(f"发现 {problems} 个问题，按上面的提示逐条处理。")
        raise SystemExit(1)
    print("✓ 全部正常，可以直接 python scripts/dev.py start")


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "start"
    actions = {
        "start": start,
        "run": run_foreground,
        "db": db_only,
        "stop": stop,
        "status": status,
        "logs": logs,
        "doctor": doctor,
    }
    if action not in actions:
        print(f"用法：python scripts/dev.py [{'|'.join(actions)}]")
        return 1
    actions[action]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
