#!/usr/bin/env bash
# image-web Docker 一键部署脚本（容器 + 内置 PostgreSQL）
#
# 自动完成：安装 Docker（如缺失）→ 生成 .env（随机数据库口令/会话密钥）
#           → 构建镜像 → 启动 db 与 web → 等待健康检查 → 打印访问信息。
#
# 用法：
#   sudo ./deploy/docker-install.sh                 # 默认 8000 端口
#   sudo ./deploy/docker-install.sh --port 8080
#   sudo PUID_APP_DIR=/srv/image-web ./deploy/docker-install.sh
#
# 重复执行是安全的：已有 .env 与数据卷都会保留，仅重建镜像并滚动重启。
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/image-web}"
PORT="${PORT:-8000}"
COMPOSE_PROJECT="${COMPOSE_PROJECT:-image-web}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --dir) APP_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 1 ;;
  esac
done

log() { printf '\n==> %s\n' "$*"; }
die() { printf '错误：%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请以 root 运行：sudo $0"

# ---------------------------------------------------------------------------
# 1. 安装 Docker 与 Compose 插件
# ---------------------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
  log "安装 Docker"
  if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc || \
      curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    . /etc/os-release
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} ${VERSION_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
    PKG="$(command -v dnf || command -v yum)"
    "$PKG" install -y ca-certificates curl
    "$PKG" install -y docker docker-compose-plugin || "$PKG" install -y docker docker-compose
  else
    die "未识别的包管理器，请先手动安装 Docker"
  fi
fi

systemctl enable --now docker >/dev/null 2>&1 || true
docker info >/dev/null 2>&1 || die "Docker 未能启动"

# 兼容 compose v2 插件与独立 docker-compose
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  die "缺少 Docker Compose（docker compose 或 docker-compose）"
fi
log "使用 Compose：${COMPOSE[*]}"

# ---------------------------------------------------------------------------
# 2. 代码就位
# ---------------------------------------------------------------------------
log "同步代码到 $APP_DIR"
mkdir -p "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --exclude '.git' --exclude '.venv' --exclude 'data' \
              --exclude '__pycache__' --exclude '*.pyc' "$SRC_DIR"/ "$APP_DIR"/
  else
    (cd "$SRC_DIR" && tar --exclude=.git --exclude=.venv --exclude=data \
        --exclude=__pycache__ --exclude='*.pyc' -cf - .) | (cd "$APP_DIR" && tar -xf -)
  fi
fi
cd "$APP_DIR"

# 本地目录代替 Docker 卷，方便备份与迁移；容器内以 UID 10001 运行，需可写
mkdir -p "$APP_DIR/data" "$APP_DIR/db-data"
chmod 777 "$APP_DIR/data" "$APP_DIR/db-data"

# ---------------------------------------------------------------------------
# 3. 环境变量文件
# ---------------------------------------------------------------------------
rand() { head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 24; }

if [ ! -f .env ]; then
  log "生成 .env"
  cat > .env <<EOF
POSTGRES_DB=imageweb
POSTGRES_USER=imageweb
POSTGRES_PASSWORD=$(rand)
DB_IMAGE=${DB_IMAGE:-postgres:16-alpine}
BASE_IMAGE=${BASE_IMAGE:-python:3.13-slim}
IMAGE_WEB_SECRET_KEY=$(head -c 36 /dev/urandom | base64 | tr -d '/+=' | head -c 48)
IMAGE_WEB_PORT=${PORT}
IMAGE_WEB_ADMIN_EMAIL=admin@example.com
IMAGE_WEB_ADMIN_PASSWORD=$(head -c 12 /dev/urandom | base64 | tr -d '/+=' | head -c 16)
IMAGE_WEB_ADMIN_NAME=系统管理员
IMAGE_WEB_ADMIN_DEPARTMENT=信息中心
IMAGE_WEB_MAX_UPLOAD_BYTES=21474836480
IMAGE_WEB_DISPLAY_TZ=Asia/Shanghai
IMAGE_WEB_COOKIE_SECURE=false
EOF
  chmod 600 .env
else
  log "保留已有 .env（未覆盖）"
  if ! grep -q '^IMAGE_WEB_PORT=' .env; then
    echo "IMAGE_WEB_PORT=${PORT}" >> .env
  fi
fi

# ---------------------------------------------------------------------------
# 4. 构建并启动
# ---------------------------------------------------------------------------
COMPOSE_V2=0
if [ "${COMPOSE[0]}" = "docker" ]; then
  COMPOSE_V2=1
fi

if [ "$COMPOSE_V2" = "0" ]; then
  # docker-compose 1.x 重建容器会读旧镜像的 ContainerConfig，新版 Docker 已不返回该字段，
  # 重跑时直接 up 会抛 KeyError。先移除本项目容器（数据在 ./data 与 ./db-data 中）。
  log "检测到 docker-compose 1.x，先移除旧容器以避开 ContainerConfig 缺陷"
  STALE_IDS="$(docker ps -aq --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}")"
  if [ -n "$STALE_IDS" ]; then
    docker rm -f $STALE_IDS >/dev/null 2>&1 || true
  fi
fi

log "构建镜像并启动数据库容器（首次构建需下载依赖，请稍候）"
"${COMPOSE[@]}" -p "$COMPOSE_PROJECT" up -d --build db

READY_DB=0
for _ in $(seq 1 90); do
  CID="$(docker ps -aq --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" \
    --filter "label=com.docker.compose.service=db" | head -1)"
  if [ -n "$CID" ]; then
    STATUS="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$CID" 2>/dev/null || true)"
    if [ "$STATUS" = "healthy" ]; then READY_DB=1; break; fi
  fi
  sleep 1
done
[ "$READY_DB" = "1" ] || log "数据库未在预期时间内就绪，继续启动应用"

log "启动应用容器"
"${COMPOSE[@]}" -p "$COMPOSE_PROJECT" up -d --build web

log "等待服务就绪"
READY=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then READY=1; break; fi
  sleep 1
done
if [ "$READY" != "1" ]; then
  "${COMPOSE[@]}" -p "$COMPOSE_PROJECT" ps || true
  "${COMPOSE[@]}" -p "$COMPOSE_PROJECT" logs --tail 60 web || true
  die "服务未能在 60 秒内就绪"
fi

ADMIN_PW="$(grep -E '^IMAGE_WEB_ADMIN_PASSWORD=' .env | cut -d= -f2- || true)"
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
log "部署完成"
cat <<EOF

  访问地址   http://${IP:-127.0.0.1}:${PORT}
  管理员     admin@example.com
  初始口令   ${ADMIN_PW}
  项目目录   ${APP_DIR}
  配置文件   ${APP_DIR}/.env
  日志       ${COMPOSE[*]} -p ${COMPOSE_PROJECT} logs -f web
  停止       ${COMPOSE[*]} -p ${COMPOSE_PROJECT} down
  升级       git pull && ${COMPOSE[*]} -p ${COMPOSE_PROJECT} up -d --build

  数据保存在 Docker 卷 ${COMPOSE_PROJECT}_db-data（数据库）与 ${COMPOSE_PROJECT}_data（镜像文件）。

EOF
