<#
.SYNOPSIS
    AgentSphere Lab 通用本地部署脚本（Windows PowerShell）
.EXAMPLE
    .\deploy.ps1
    .\deploy.ps1 -Port 8766
    .\deploy.ps1 -SetupOnly
    .\deploy.ps1 -SkipTests
#>
param(
    [int]$Port = 8765,
    [switch]$SetupOnly,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 1. 检测 Python 3.11+
$PyCmd = $null
$PyArgs = @()

if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3.11 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $PyCmd = "py"
        $PyArgs = @("-3.11")
    }
}

if (-not $PyCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    & python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $PyCmd = "python"
        $PyArgs = @()
    }
}

if (-not $PyCmd) {
    Write-Error "未找到 Python 3.11+，请先安装 Python 3.11 或以上版本并确保 py / python 在 PATH 中。"
    exit 1
}

Write-Host "==> 使用解释器: $(& $PyCmd @PyArgs --version)"

# 2. 创建项目虚拟环境并安装固定版本依赖
Write-Host "==> 初始化虚拟环境并安装依赖..."
& $PyCmd @PyArgs run.py --setup

# 3. 环境自检
Write-Host "==> 执行环境自检..."
& $PyCmd @PyArgs run.py --check

# 4. 离线单元测试
if (-not $SkipTests) {
    Write-Host "==> 运行离线单元测试..."
    & .\.venv\Scripts\python.exe -m unittest discover -s tests -v
}

if ($SetupOnly) {
    Write-Host "==> 初始化完成。后续可直接双击 start.cmd 或运行: $PyCmd $($PyArgs -join ' ') run.py --port $Port"
    exit 0
}

# 5. 启动本地 Web 服务
Write-Host "==> 启动 AgentSphere Lab：http://127.0.0.1:$Port"
& $PyCmd @PyArgs run.py --port $Port
