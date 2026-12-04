#!/usr/bin/env bash
# image-web 一键安装脚本（原生部署：Python + PostgreSQL + systemd）
#
# 适用于 Debian/Ubuntu（apt）与 RHEL/CentOS/Rocky/Alma（dnf/yum）。
# 自动完成：系统依赖 → 专用用户 → PostgreSQL 库/角色 → 代码就位 → 虚拟环境
#           → 配置文件（随机口令/密钥）→ systemd 服务 → 启动并健康检查。
#
# 用法：
#   sudo ./deploy/install.sh                       # 安装到 /opt/image-web，端口 8000
#   sudo APP_DIR=/srv/image-web PORT=8080 ./deploy/install.sh
#   sudo ./deploy/install.sh --db-password '强密码' --admin-password 'AdminPass123!'
#
# 重复执行是安全的：已有的库、用户、配置与数据目录都会保留。
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/image-web}"
if [ -n "${PORT:-}" ]; then PORT_EXPLICIT=1; fi
PORT="${PORT:-8000}"
HOST="${HOST:-0.0.0.0}"
SERVICE_NAME="${SERVICE_NAME:-image-web}"
APP_USER="${APP_USER:-imageweb}"
DB_NAME="${DB_NAME:-imageweb}"
DB_USER="${DB_USER:-imageweb}"
DB_PASSWORD="${DB_PASSWORD:-}"
ADMIN_EMAIL="${ADMIN_EMAIL:-admin@example.com}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"
ADMIN_NAME="${ADMIN_NAME:-系统管理员}"
ADMIN_DEPARTMENT="${ADMIN_DEPARTMENT:-信息中心}"
ENV_DIR="/etc/${SERVICE_NAME}"
ENV_FILE="${ENV_DIR}/${SERVICE_NAME}.env"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --db-password) DB_PASSWORD="$2"; shift 2 ;;
    --admin-password) ADMIN_PASSWORD="$2"; ADMIN_PASSWORD_EXPLICIT=1; shift 2 ;;
    --admin-email) ADMIN_EMAIL="$2"; ADMIN_EMAIL_EXPLICIT=1; shift 2 ;;
    --port) PORT="$2"; PORT_EXPLICIT=1; shift 2 ;;
    --dir) APP_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 1 ;;
  esac
done

log() { printf '\n==> %s\n' "$*"; }
die() { printf '错误：%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请以 root 运行：sudo $0"

# ---------------------------------------------------------------------------
# 1. 系统依赖
# ---------------------------------------------------------------------------
log "安装系统依赖"
if command -v apt-get >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip postgresql postgresql-contrib \
                         ca-certificates curl rsync tzdata
  PG_SERVICE="postgresql"
elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
  PKG="$(command -v dnf || command -v yum)"
  "$PKG" install -y python3 python3-pip postgresql-server postgresql-contrib \
                   ca-certificates curl rsync tzdata
  PG_SERVICE="postgresql"
  if [ ! -f /var/lib/pgsql/data/PG_VERSION ]; then
    log "初始化 PostgreSQL 数据目录"
    postgresql-setup --initdb >/dev/null 2>&1 || /usr/bin/initdb -D /var/lib/pgsql/data >/dev/null
  fi
else
  die "未识别的包管理器（需要 apt / dnf / yum）"
fi

command -v python3 >/dev/null 2>&1 || die "python3 安装失败"
PY_OK="$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 11) else 0)')"
[ "$PY_OK" = "1" ] || die "需要 Python 3.11 及以上，当前 $(python3 -V)"

log "启动 PostgreSQL"
systemctl enable --now "$PG_SERVICE" >/dev/null 2>&1 || true
for _ in $(seq 1 30); do
  pg_isready -q && break
  sleep 1
done
pg_isready -q || die "PostgreSQL 未能启动"

# ---------------------------------------------------------------------------
# 2. 专用系统用户
# ---------------------------------------------------------------------------
if ! id "$APP_USER" >/dev/null 2>&1; then
  log "创建系统用户 $APP_USER"
  useradd --system --create-home --home-dir "/home/$APP_USER" --shell /usr/sbin/nologin "$APP_USER"
fi

# ---------------------------------------------------------------------------
# 3. 数据库与角色
# ---------------------------------------------------------------------------
# 重装时以已有配置为准：从 IMAGE_WEB_DATABASE_URL 解析出口令，避免把在用库的口令改掉
if [ -n "$DB_PASSWORD" ]; then
  DB_PASSWORD_SOURCE="explicit"
elif [ -f "$ENV_FILE" ] && \
     DB_PASSWORD="$(sed -n 's#^IMAGE_WEB_DATABASE_URL=postgresql://[^:]*:\([^@]*\)@.*#\1#p' "$ENV_FILE" | head -1)" && \
     [ -n "$DB_PASSWORD" ]; then
  DB_PASSWORD_SOURCE="reused"
  log "沿用已有配置中的数据库口令"
else
  DB_PASSWORD="$(head -c 18 /dev/urandom | base64 | tr -d '/+=' | head -c 24)"
  DB_PASSWORD_SOURCE="generated"
  log "未指定数据库口令，已随机生成（写入 $ENV_FILE）"
fi

as_postgres() {
  if command -v runuser >/dev/null 2>&1; then
    runuser -u postgres -- "$@"
  else
    su postgres -c "$(printf '%q ' "$@")"
  fi
}

# SQL 走标准输入，避免口令出现在进程命令行（ps）里
psql_stdin() {
  as_postgres psql -v ON_ERROR_STOP=1 -q -f -
}

alter_role_password() {
  psql_stdin <<SQL
ALTER ROLE "${DB_USER}" WITH LOGIN PASSWORD '${DB_PASSWORD}';
SQL
}

create_role() {
  psql_stdin <<SQL
CREATE ROLE "${DB_USER}" LOGIN PASSWORD '${DB_PASSWORD}';
SQL
}

log "创建数据库角色与库"
if as_postgres psql -v ON_ERROR_STOP=1 -tAc \
     "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'" | grep -q 1; then
  case "$DB_PASSWORD_SOURCE" in
    reused)
      log "角色 ${DB_USER} 已存在，保留原口令" ;;
    generated)
      alter_role_password
      log "已为已存在的角色 ${DB_USER} 设置新口令" ;;
    explicit)
      alter_role_password
      log "已按 --db-password 更新角色 ${DB_USER} 的口令" ;;
  esac
else
  create_role
fi
as_postgres psql -v ON_ERROR_STOP=1 -tAc \
  "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1 || \
  as_postgres createdb -O "${DB_USER}" "${DB_NAME}"

# ---------------------------------------------------------------------------
# 4. 代码就位
# ---------------------------------------------------------------------------
log "同步代码到 $APP_DIR"
mkdir -p "$APP_DIR"
if [ "$SRC_DIR" != "$APP_DIR" ]; then
  rsync -a --delete \
    --exclude '.git' --exclude '.venv' --exclude 'data' --exclude '__pycache__' \
    --exclude '*.pyc' --exclude 'tests' \
    "$SRC_DIR"/ "$APP_DIR"/
fi
mkdir -p "$APP_DIR/data"
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

log "创建虚拟环境并安装依赖"
if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"
chown -R "$APP_USER:$APP_USER" "$APP_DIR/.venv"

# ---------------------------------------------------------------------------
# 5. 配置文件
# ---------------------------------------------------------------------------
mkdir -p "$ENV_DIR"
if [ -f "$ENV_FILE" ]; then
  log "保留已有配置 $ENV_FILE"
  EXISTING_DB_URL="$(grep -E '^IMAGE_WEB_DATABASE_URL=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)"
  [ -n "$EXISTING_DB_URL" ] && DB_URL="$EXISTING_DB_URL" || \
    DB_URL="postgresql://${DB_USER}:${DB_PASSWORD}@127.0.0.1:5432/${DB_NAME}"
  # 显式传入的 --port / --admin-* 应当覆盖旧值，否则重装时改了参数却不生效
  if [ -n "${PORT_EXPLICIT:-}" ] || [ -n "${ADMIN_EMAIL_EXPLICIT:-}" ] || [ -n "${ADMIN_PASSWORD_EXPLICIT:-}" ]; then
    sed -i \
      -e "s#^IMAGE_WEB_PORT=.*#IMAGE_WEB_PORT=${PORT}#" \
      -e "s#^IMAGE_WEB_DATABASE_URL=.*#IMAGE_WEB_DATABASE_URL=${DB_URL}#" \
      "$ENV_FILE"
    [ -n "${ADMIN_EMAIL_EXPLICIT:-}" ] && \
      sed -i "s#^IMAGE_WEB_ADMIN_EMAIL=.*#IMAGE_WEB_ADMIN_EMAIL=${ADMIN_EMAIL}#" "$ENV_FILE"
    [ -n "${ADMIN_PASSWORD_EXPLICIT:-}" ] && \
      sed -i "s#^IMAGE_WEB_ADMIN_PASSWORD=.*#IMAGE_WEB_ADMIN_PASSWORD=${ADMIN_PASSWORD}#" "$ENV_FILE"
    chmod 640 "$ENV_FILE"
    log "已按命令行参数更新 $ENV_FILE 中的对应项"
  fi
else
  log "写入配置 $ENV_FILE"
  if [ -z "$ADMIN_PASSWORD" ]; then
    ADMIN_PASSWORD="$(head -c 12 /dev/urandom | base64 | tr -d '/+=' | head -c 16)"
  fi
  DB_URL="postgresql://${DB_USER}:${DB_PASSWORD}@127.0.0.1:5432/${DB_NAME}"
  cat > "$ENV_FILE" <<EOF
# image-web 配置（由 deploy/install.sh 生成，修改后 systemctl restart ${SERVICE_NAME}）
IMAGE_WEB_HOST=${HOST}
IMAGE_WEB_PORT=${PORT}
IMAGE_WEB_WORKERS=1
IMAGE_WEB_LOG_LEVEL=INFO

IMAGE_WEB_DATABASE_URL=${DB_URL}
IMAGE_WEB_DB_POOL_MIN=1
IMAGE_WEB_DB_POOL_MAX=10

IMAGE_WEB_DATA_DIR=${APP_DIR}/data
IMAGE_WEB_MAX_UPLOAD_BYTES=21474836480
IMAGE_WEB_MIN_FREE_BYTES=1073741824
IMAGE_WEB_CHUNK_SIZE=8388608
IMAGE_WEB_UPLOAD_SESSION_TTL_HOURS=48

IMAGE_WEB_SESSION_MAX_AGE=43200
IMAGE_WEB_COOKIE_SECURE=false
IMAGE_WEB_ALLOW_REGISTRATION=true
IMAGE_WEB_DISPLAY_TZ=Asia/Shanghai
IMAGE_WEB_PER_PAGE=20
IMAGE_WEB_APP_NAME=镜像托管平台
IMAGE_WEB_APP_SUBTITLE=操作系统镜像上传与分发

IMAGE_WEB_ADMIN_EMAIL=${ADMIN_EMAIL}
IMAGE_WEB_ADMIN_PASSWORD=${ADMIN_PASSWORD}
IMAGE_WEB_ADMIN_NAME=${ADMIN_NAME}
IMAGE_WEB_ADMIN_DEPARTMENT=${ADMIN_DEPARTMENT}
EOF
  chmod 640 "$ENV_FILE"
  chown "root:$APP_USER" "$ENV_FILE"
fi

# ---------------------------------------------------------------------------
# 6. systemd 服务
# ---------------------------------------------------------------------------
UNIT_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
log "安装 systemd 服务 $SERVICE_NAME"
if [ -f "$UNIT_FILE" ]; then
  BACKUP="${UNIT_FILE}.bak.$(date +%Y%m%d%H%M%S)"
  cp -a "$UNIT_FILE" "$BACKUP"
  log "已备份原单元文件到 $BACKUP"
else
  BACKUP=""
fi

# 应用目录若位于 /tmp 或用户家目录，systemd 的 PrivateTmp / ProtectHome 会挡住它
HARDEN_TMP="PrivateTmp=true"
HARDEN_HOME="ProtectHome=true"
case "$APP_DIR" in
  /tmp/*) HARDEN_TMP="# PrivateTmp 关闭：应用目录位于 /tmp" ;;
esac
case "$APP_DIR" in
  /home/*) HARDEN_HOME="# ProtectHome 关闭：应用目录位于用户家目录" ;;
esac

sed -e "s#/mnt/image-web#${APP_DIR}#g" \
    -e "s#^User=.*#User=${APP_USER}#" \
    -e "s#^Group=.*#Group=${APP_USER}#" \
    -e "s#^EnvironmentFile=.*#EnvironmentFile=-${ENV_FILE}#" \
    -e "s#^PrivateTmp=true#${HARDEN_TMP}#" \
    -e "s#^ProtectHome=true#${HARDEN_HOME}#" \
    "$SRC_DIR/deploy/image-web.service" > "$UNIT_FILE"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
systemctl restart "$SERVICE_NAME"

# ---------------------------------------------------------------------------
# 7. 健康检查（失败时回滚单元文件，避免破坏既有部署）
# ---------------------------------------------------------------------------
log "等待服务就绪"
EFFECTIVE_PORT="$(sed -n 's/^IMAGE_WEB_PORT=//p' "$ENV_FILE" 2>/dev/null | head -1)"
EFFECTIVE_PORT="${EFFECTIVE_PORT:-$PORT}"
READY=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:${EFFECTIVE_PORT}/healthz" >/dev/null 2>&1; then READY=1; break; fi
  sleep 1
done
if [ "$READY" != "1" ]; then
  systemctl --no-pager status "$SERVICE_NAME" || true
  journalctl -u "$SERVICE_NAME" -n 40 --no-pager || true
  if [ -n "$BACKUP" ]; then
    log "回滚到原有单元文件 $BACKUP"
    cp -a "$BACKUP" "$UNIT_FILE"
    systemctl daemon-reload
    systemctl restart "$SERVICE_NAME" || true
  else
    systemctl disable "$SERVICE_NAME" >/dev/null 2>&1 || true
    rm -f "$UNIT_FILE"
    systemctl daemon-reload
  fi
  die "服务未能在 60 秒内就绪，已回滚"
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
ADMIN_SHOWN="${ADMIN_EMAIL}"
log "安装完成"
cat <<EOF

  访问地址   http://${IP:-127.0.0.1}:${PORT}
  管理员     ${ADMIN_SHOWN}
  配置文件   ${ENV_FILE}
  数据目录   ${APP_DIR}/data
  服务管理   systemctl {status|restart|stop} ${SERVICE_NAME}
  日志       journalctl -u ${SERVICE_NAME} -f

EOF
if [ -f "$ENV_FILE" ] && [ -z "${ADMIN_PASSWORD}" ]; then
  echo "  管理员初始口令见 ${ENV_FILE} 中的 IMAGE_WEB_ADMIN_PASSWORD（首次登录强制改密）"
  echo
fi
