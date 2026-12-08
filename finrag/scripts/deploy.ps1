# =============================================================================
#  FinRAG 一键部署脚本（Windows PowerShell）
#
#  用法（在项目根目录或任意位置）：
#      powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1
#      powershell -ExecutionPolicy Bypass -File scripts\deploy.ps1 -SkipBuild
#
#  脚本会自动完成：
#    1) 没有 .env 时从 .env.example 生成，并随机生成数据库密码；
#    2) 校验 DASHSCOPE_API_KEY 是否已填写；
#    3) 创建 var/uploads、data 等挂载目录；
#    4) docker compose up -d --build --wait，等待所有服务健康；
#    5) 打印访问地址与常用排障命令。
# =============================================================================
param(
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

function Write-Step([string]$Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function New-RandomSecret([int]$Length = 24) {
    $chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    -join (1..$Length | ForEach-Object { $chars[(Get-Random -Maximum $chars.Length)] })
}

Write-Host "FinRAG 一键部署" -ForegroundColor Green
Write-Host "项目目录：$ProjectRoot"

# ---------------------------------------------------------------------------
# 1. 环境变量文件
# ---------------------------------------------------------------------------
Write-Step "检查 .env"
if (-not (Test-Path ".env")) {
    if (-not (Test-Path ".env.example")) {
        throw "缺少 .env.example，无法生成 .env"
    }
    Copy-Item ".env.example" ".env"
    $mysqlPassword = New-RandomSecret
    $rootPassword = New-RandomSecret
    $content = Get-Content ".env" -Raw -Encoding UTF8
    $content = $content -replace "(?m)^MYSQL_PASSWORD=.*$", "MYSQL_PASSWORD=$mysqlPassword"
    $content = $content -replace "(?m)^MYSQL_ROOT_PASSWORD=.*$", "MYSQL_ROOT_PASSWORD=$rootPassword"
    Set-Content ".env" $content -Encoding UTF8 -NoNewline
    Write-Host "已生成 .env 并写入随机数据库密码。"
} else {
    Write-Host ".env 已存在，保持不变。"
}

# ---------------------------------------------------------------------------
# 2. 校验 API Key
# ---------------------------------------------------------------------------
Write-Step "校验 DASHSCOPE_API_KEY"
$envText = Get-Content ".env" -Raw -Encoding UTF8
if ($envText -match "DASHSCOPE_API_KEY=\s*(sk-xxx[^\r\n]*)?\s*(\r?\n|$)") {
    Write-Host "未填写有效的 DASHSCOPE_API_KEY。" -ForegroundColor Yellow
    Write-Host "请编辑 .env，把 DASHSCOPE_API_KEY 改为阿里云百炼控制台申请的 Key 后重新执行本脚本。"
    Write-Host "（知识库/检索功能仍可启动，但问答接口会返回 502）"
    $answer = Read-Host "仍要继续部署吗？(y/N)"
    if ($answer -notmatch "^[yY]") { exit 1 }
}

# ---------------------------------------------------------------------------
# 3. 挂载目录
# ---------------------------------------------------------------------------
Write-Step "创建挂载目录"
foreach ($dir in @("var\uploads", "var\logs", "data")) {
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        Write-Host "已创建 $dir"
    }
}

# ---------------------------------------------------------------------------
# 4. 检查 Docker
# ---------------------------------------------------------------------------
Write-Step "检查 Docker"
try {
    docker version --format "{{.Server.Version}}" | Out-Null
} catch {
    throw "无法连接 Docker 引擎，请先启动 Docker Desktop。"
}
$composeVersion = docker compose version
Write-Host "Docker 就绪：$composeVersion"

# ---------------------------------------------------------------------------
# 5. 启动
# ---------------------------------------------------------------------------
Write-Step "构建并启动全部服务（首次构建约 5-15 分钟）"
$args = @("compose", "up", "-d", "--wait")
if (-not $SkipBuild) { $args += "--build" }
& docker @args
if ($LASTEXITCODE -ne 0) {
    Write-Host "启动失败，请查看日志：docker compose logs --tail=200" -ForegroundColor Red
    exit 1
}

# ---------------------------------------------------------------------------
# 6. 状态
# ---------------------------------------------------------------------------
Write-Step "服务状态"
docker compose ps

Write-Host ""
Write-Host "部署完成，访问地址：" -ForegroundColor Green
Write-Host "  Web 前端      http://localhost/"
Write-Host "  接口文档      http://localhost:8000/docs"
Write-Host "  免构建控制台  http://localhost:8000/ui/"
Write-Host ""
Write-Host "下一步：导入制度文本（首次建议先跑演示语料）"
Write-Host "  docker compose exec backend python /app/scripts/ingest.py --path /app/data/demo"
Write-Host ""
Write-Host "排障：docker compose logs -f backend / docker compose ps"
exit 0
