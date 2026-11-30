<#
.SYNOPSIS
    AgentSphere Lab 通用本地部署脚本（Windows PowerShell）
.EXAMPLE
    .\deploy.ps1
    .\deploy.ps1 -Port 8766
    .\deploy.ps1 -Python "C:\Python311\python.exe"
    .\deploy.ps1 -SetupOnly
    .\deploy.ps1 -SkipTests
#>
param(
    [int]$Port = 8765,
    [string]$Python = "",
    [switch]$SetupOnly,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

function Test-ValidPython {
    param([string]$Cmd, [string[]]$ArgsPrefix = @())
    try {
        & $Cmd @ArgsPrefix -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

# 1. 检测 Python 3.11+
$PyCmd = $null
$PyArgs = @()

if ($Python) {
    if (Test-ValidPython -Cmd $Python) {
        $PyCmd = $Python
    } else {
        Write-Error "指定的 Python 不可用或版本低于 3.11: $Python"
        exit 1
    }
}

if (-not $PyCmd -and (Get-Command py -ErrorAction SilentlyContinue)) {
    foreach ($ver in @("-3.11", "-3.12", "-3.13")) {
        if (Test-ValidPython -Cmd "py" -ArgsPrefix @($ver)) {
            $PyCmd = "py"
            $PyArgs = @($ver)
            break
        }
    }
}

if (-not $PyCmd -and (Get-Command python -ErrorAction SilentlyContinue)) {
    if (Test-ValidPython -Cmd "python") {
        $PyCmd = "python"
    }
}

if (-not $PyCmd -and (Get-Command uv -ErrorAction SilentlyContinue)) {
    $uvPy = (& uv python find ">=3.11" 2>$null | Select-Object -First 1)
    if ($uvPy -and (Test-ValidPython -Cmd $uvPy)) {
        $PyCmd = $uvPy
    }
}

if (-not $PyCmd) {
    Write-Error "未找到 Python 3.11+。请先安装 Python 3.11+，或使用 -Python 指定解释器路径。"
    exit 1
}

Write-Host "==> 使用解释器: $(& $PyCmd @PyArgs --version)"

# 兼容 httpx 0.28.1：移除 NO_PROXY / no_proxy 中的 ::1 / [::1]
foreach ($varName in @("NO_PROXY", "no_proxy")) {
    $val = [Environment]::GetEnvironmentVariable($varName)
    if ($val) {
        $cleaned = ($val -split "," | ForEach-Object { $_.Trim() } | Where-Object { $_ -and $_ -ne "::1" -and $_ -ne "[::1]" }) -join ","
        [Environment]::SetEnvironmentVariable($varName, $cleaned)
    }
}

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
