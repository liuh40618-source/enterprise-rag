# 一键拉取执行（PowerShell）
#   .\deploy.ps1 init -Repo <地址> -Dir C:\rag    首次部署
#   .\deploy.ps1 update                          更新并重启
#   .\deploy.ps1 bootstrap                       只装环境
#   .\deploy.ps1 dev status                      透传 dev.py
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    $py = (Get-Command python -ErrorAction SilentlyContinue).Source
}
if (-not $py) {
    Write-Host "✗ 找不到 python。请先安装 Python 并确保它在 PATH 里" -ForegroundColor Red
    exit 1
}

& $py scripts/deploy.py @args
exit $LASTEXITCODE
