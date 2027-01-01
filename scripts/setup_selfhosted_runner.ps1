# 在你自己的 Windows 机器上部署 self-hosted runner（用于"在你自己网络里验证"）
#
# 用法（管理员 PowerShell）：
#   ./scripts/setup_selfhosted_runner.ps1 -Token <repo-scoped-registration-token> [-Label self-hosted-win]
#
# 注册令牌获取：GitHub 仓库 Settings -> Actions -> Runners -> New self-hosted runner，
# 复制页面底部 configure 命令里的 token（有效期 24h）。也可用 fine-grained PAT 生成
# 作用域仅限本仓库的 token（repo scope 足够）。
param(
    [Parameter(Mandatory = $true)][string]$Token,
    [string]$Label = "self-hosted-win",
    [string]$WorkDir = "$env:LOCALAPPDATA\ghaccel-runner"
)

$ErrorActionPreference = "Stop"
$repo = "2489742701/STOP-GithubFasterChina"

New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
Set-Location $WorkDir

$zip = Join-Path $WorkDir "runner.zip"
Invoke-WebRequest -Uri "https://github.com/actions/runner/releases/download/v2.322.0/actions-runner-win-x64-2.322.0.zip" -OutFile $zip
Expand-Archive -Path $zip -DestinationPath $WorkDir -Force

# 注册（交互式参数改为非交互）
& (Join-Path $WorkDir "config.cmd") --url "https://github.com/$repo" --token $Token --labels $Label --unattended

# 作为服务常驻（开机自启，机器常开即可）
& (Join-Path $WorkDir "svc.cmd") install
& (Join-Path $WorkDir "svc.cmd") start

Write-Host "runner 已安装并启动，label=$Label。" -ForegroundColor Green
Write-Host "之后可在仓库 Actions 页面确认 runner 在线；定时任务默认仍用云端，" -ForegroundColor Gray
Write-Host "需要'你家网络'结论时，用 workflow_dispatch 手动触发并选择 self-hosted-win。" -ForegroundColor Gray
