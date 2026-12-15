#!/usr/bin/env bash
# 一键拉取执行：git 拉取 -> 自举环境 -> 启停服务
#   ./deploy.sh init --repo <地址> --dir /opt/rag   首次部署
#   ./deploy.sh update                             更新并重启
#   ./deploy.sh bootstrap                          只装环境
#   ./deploy.sh dev status                         透传 dev.py
set -e
cd "$(dirname "$0")"

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY=".venv/bin/python"
# 首次部署时可能还没有 .venv，退回系统 python 去自举
[ -x "$PY" ] || PY="$(command -v python3 || command -v python)"

exec "$PY" scripts/deploy.py "$@"
