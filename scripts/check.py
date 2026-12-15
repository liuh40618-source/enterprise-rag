"""一键回归测试：自动探测依赖，按可用能力分组运行。

用法：
    .venv/Scripts/python.exe scripts/check.py            # 离线测试（永远能跑）
    .venv/Scripts/python.exe scripts/check.py --all      # 加上服务/DB 测试
    .venv/Scripts/python.exe scripts/check.py --live     # 只跑真实链路
    .venv/Scripts/python.exe scripts/check.py --list     # 列出分组

为什么要分组：
- 开发时只关心"我改的代码有没有把接线改坏"，离线测试秒级反馈
- 上线前才需要连真库、真模型跑一遍完整链路
- 混在一起的结果没意义：环境不可用导致的失败会淹没真正的代码回归

退出码：0 = 全部通过；1 = 有失败；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import re
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "Scripts" / "python.exe"
if not PY.exists():
    PY = ROOT / ".venv" / "bin" / "python"
if not PY.exists():
    PY = Path(sys.executable)

TESTS = ROOT / "tests"

# 纯逻辑测试：不连数据库、不连服务、不调模型
OFFLINE = [
    ("smoke_rag_quality", "分块、阈值、记忆、引用与质量评测"),
    ("smoke_config_guard", "启动配置安全门禁"),
    ("smoke_engineering", "限流/幂等/Docker/CI/前端拆分"),
    ("smoke_observability", "request_id 与指标"),
    ("smoke_migrations", "版本化迁移文件校验"),
    ("smoke_audit", "全量审计服务"),
    ("smoke_backup", "备份校验与恢复门槛"),
    ("smoke_auth_security", "口令哈希与 token 租户绑定"),
    ("smoke_params", "参数接线 / 防延伸分档 / 鉴权"),
    ("smoke_external_library", "外部库增删改语义"),
    ("smoke_closed_loop", "上传-解析-检索-问答闭环"),
]

# 需要 PostgreSQL（直连或经服务）
NEEDS_DB = [
    ("smoke_parent_db", "父块扩展与向量复用"),
    ("smoke_acl", "权限与范围隔离"),
    ("smoke_external_kb", "外部知识库同步"),
]

# 需要常驻 API 服务 + worker
NEEDS_SERVICE = [
    ("smoke_evaluation", "评测队列、报告、租户范围和元数据过滤"),
    ("smoke_connectors", "连接器配置"),
    ("smoke_dual_ui", "双端界面与登录"),
    ("smoke_e2e", "端到端问答"),
    ("smoke_file_editor", "文件在线编辑"),
    ("smoke_memory", "记忆与多进程队列"),
    ("smoke_revisit", "记忆回溯"),
    ("smoke_security", "严格模式安全回归"),
]

# 直连 PG + Ollama + LLM，不需要常驻服务
LIVE = [
    ("verify_live", "真实链路（PG + Ollama + LLM）"),
]


def port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def run_one(name: str, desc: str) -> tuple[bool, str]:
    path = TESTS / f"{name}.py"
    if not path.exists():
        return False, "文件不存在"

    try:
        proc = subprocess.run(
            [str(PY), str(path)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"},
        )
    except subprocess.TimeoutExpired:
        return False, "超时（300s）"

    out = proc.stdout + proc.stderr
    # 兼容两种输出约定：要么退出码，要么打印 "失败 N"
    m = re.findall(r"失败\s*(\d+)", out)
    reported_fail = sum(int(x) for x in m) if m else 0
    m_pass = re.findall(r"通过\s*(\d+)", out)
    reported_pass = sum(int(x) for x in m_pass) if m_pass else 0

    if proc.returncode == 0 and reported_fail == 0:
        return True, f"{reported_pass} 项通过"
    if reported_fail:
        return False, f"{reported_fail} 项失败 / {reported_pass} 项通过"
    # 退出码非 0 但没解析到统计，取最后几行便于定位
    tail = " | ".join(line.strip() for line in out.splitlines()[-3:] if line.strip())
    return False, f"退出码 {proc.returncode}：{tail[:160]}"


def main() -> int:
    ap = argparse.ArgumentParser(description="RAG 项目一键回归测试")
    ap.add_argument("--all", action="store_true", help="运行全部可运行的测试")
    ap.add_argument("--live", action="store_true", help="只运行真实链路测试")
    ap.add_argument("--list", action="store_true", help="列出测试分组")
    args = ap.parse_args()

    if args.list:
        for title, group in (
            ("离线（无需任何依赖）", OFFLINE),
            ("需要 PostgreSQL", NEEDS_DB),
            ("需要 API 服务", NEEDS_SERVICE),
            ("真实链路", LIVE),
        ):
            print(f"\n{title}")
            for name, desc in group:
                print(f"  {name:28} {desc}")
        return 0

    db_up = port_open("127.0.0.1", 5432)
    api_up = port_open("127.0.0.1", 8000)

    groups: list[tuple[str, list]] = []
    if args.live:
        groups.append(("真实链路", LIVE))
    elif args.all:
        groups.append(("离线", OFFLINE))
        groups.append(("需要 PostgreSQL", NEEDS_DB if db_up else []))
        groups.append(("需要 API 服务", NEEDS_SERVICE if api_up else []))
        groups.append(("真实链路", LIVE if db_up else []))
    else:
        groups.append(("离线", OFFLINE))

    print("=" * 64)
    print("RAG 一键回归")
    print(f"  PostgreSQL 5432: {'可用' if db_up else '不可用'}")
    print(f"  API 8000:        {'可用' if api_up else '不可用'}")
    print("=" * 64)

    passed = failed = 0
    for title, group in groups:
        if not group:
            continue
        print(f"\n-- {title} --")
        for name, desc in group:
            ok, detail = run_one(name, desc)
            flag = "PASS" if ok else "FAIL"
            print(f"  [{flag}] {name:28} {detail}")
            if ok:
                passed += 1
            else:
                failed += 1

    if not db_up and args.all:
        print("\n  提示：PostgreSQL 未启动，DB 与真实链路测试已跳过。")
        print("        启动后重跑 scripts/check.py --all")
    if not api_up and args.all:
        print("  提示：API 服务未启动，服务类测试已跳过。")
        print("        启动后重跑 scripts/check.py --all")

    print("\n" + "=" * 64)
    print(f"测试文件：通过 {passed} / 失败 {failed}")
    print("=" * 64)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
