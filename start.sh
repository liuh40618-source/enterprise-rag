#!/usr/bin/env bash
# 一键启动：./start.sh         后台启动（关掉终端服务继续跑）
#           ./start.sh run     前台启动（Ctrl+C 一起停）
#           ./start.sh stop    停止
#           ./start.sh status  状态
#           ./start.sh db      只起 PostgreSQL（别在 Docker Desktop 里直接 Run 镜像）
#           ./start.sh doctor  起不来时先跑这个
#           ./start.sh logs    日志
set -e
cd "$(dirname "$0")"

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "✗ 找不到 .venv。先执行：python -m venv .venv && .venv/Scripts/python.exe -m pip install -r requirements.txt"
  exit 1
fi

exec "$PY" scripts/dev.py "${1:-start}"
