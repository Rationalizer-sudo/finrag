#!/usr/bin/env bash
# =============================================================================
#  FinRAG 一键部署脚本（Linux / macOS / WSL）
#
#  用法：
#      bash scripts/deploy.sh              # 构建并启动
#      bash scripts/deploy.sh --skip-build # 复用已有镜像
#
#  自动完成：生成 .env 与随机密码 → 校验 API Key → 建挂载目录 →
#            docker compose up -d --wait → 打印访问地址
# =============================================================================
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

SKIP_BUILD=0
for arg in "$@"; do
    case "$arg" in
        --skip-build) SKIP_BUILD=1 ;;
        -h|--help)
            sed -n '2,12p' "$0"
            exit 0
            ;;
        *) echo "未知参数：$arg"; exit 1 ;;
    esac
done

step() { printf '\n==> %s\n' "$1"; }
secret() { LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24; }

echo "FinRAG 一键部署"
echo "项目目录：$PROJECT_ROOT"

# ---------------------------------------------------------------------------
# 1. .env
# ---------------------------------------------------------------------------
step "检查 .env"
if [ ! -f .env ]; then
    cp .env.example .env
    MYSQL_PASSWORD="$(secret)"
    MYSQL_ROOT_PASSWORD="$(secret)"
    sed -i.bak \
        -e "s|^MYSQL_PASSWORD=.*|MYSQL_PASSWORD=${MYSQL_PASSWORD}|" \
        -e "s|^MYSQL_ROOT_PASSWORD=.*|MYSQL_ROOT_PASSWORD=${MYSQL_ROOT_PASSWORD}|" \
        .env && rm -f .env.bak
    echo "已生成 .env 并写入随机数据库密码。"
else
    echo ".env 已存在，保持不变。"
fi

# ---------------------------------------------------------------------------
# 2. API Key
# ---------------------------------------------------------------------------
step "校验 DASHSCOPE_API_KEY"
if grep -qE '^DASHSCOPE_API_KEY=\s*$|^DASHSCOPE_API_KEY=sk-xxx' .env; then
    echo "警告：.env 中 DASHSCOPE_API_KEY 尚未填写，问答接口会返回 502。"
    echo "      请填写阿里云百炼 API Key 后重新执行本脚本。"
    if [ -t 0 ]; then
        read -r -p "仍要继续部署吗？(y/N) " answer
        case "$answer" in [yY]*) ;; *) exit 1 ;; esac
    fi
fi

# ---------------------------------------------------------------------------
# 3. 挂载目录
# ---------------------------------------------------------------------------
step "创建挂载目录"
mkdir -p var/uploads var/logs data
chmod 777 var/uploads 2>/dev/null || true
echo "已就绪：var/uploads、data"

# ---------------------------------------------------------------------------
# 4. Docker
# ---------------------------------------------------------------------------
step "检查 Docker"
if ! docker info >/dev/null 2>&1; then
    echo "无法连接 Docker 引擎，请先启动 Docker Desktop / dockerd。" >&2
    exit 1
fi
if docker compose version >/dev/null 2>&1; then
    COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE=(docker-compose)
else
    echo "未找到 docker compose 插件或 docker-compose。" >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# 5. 启动
# ---------------------------------------------------------------------------
step "构建并启动全部服务（首次约 5-15 分钟）"
ARGS=(up -d --wait)
[ "$SKIP_BUILD" -eq 0 ] && ARGS+=(--build)
"${COMPOSE[@]}" "${ARGS[@]}"

step "服务状态"
"${COMPOSE[@]}" ps

cat <<'EOF'

部署完成，访问地址：
  Web 前端      http://localhost/
  接口文档      http://localhost:8000/docs
  免构建控制台  http://localhost:8000/ui/

下一步：导入制度文本（首次建议先跑演示语料）
  docker compose exec backend python /app/scripts/ingest.py --path /app/data/demo
EOF
