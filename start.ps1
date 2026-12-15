# 一键启动（PowerShell）
#   .\start.ps1          后台启动（关掉终端服务继续跑）
#   .\start.ps1 run      前台启动（Ctrl+C 一起停）
#   .\start.ps1 stop     停止
#   .\start.ps1 status   状态
#   .\start.ps1 db       只起 PostgreSQL（别在 Docker Desktop 里直接 Run 镜像）
#   .\start.ps1 doctor   起不来时先跑这个
#   .\start.ps1 logs     日志
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = ".venv\bin\python" }
if (-not (Test-Path $py)) {
    Write-Host "✗ 找不到 .venv。先执行：python -m venv .venv; .venv\Scripts\python.exe -m pip install -r requirements.txt" -ForegroundColor Red
    exit 1
}

$action = if ($args.Count -gt 0) { $args[0] } else { "start" }
& $py "scripts/dev.py" $action
exit $LASTEXITCODE
