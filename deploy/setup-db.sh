#!/usr/bin/env bash
# 初始化 PostgreSQL 数据库与角色（幂等，可重复执行）。
#
# 用法：
#   sudo ./deploy/setup-db.sh                    # 使用默认库名/用户名
#   sudo DB_NAME=imageweb DB_USER=imageweb DB_PASSWORD='强密码' ./deploy/setup-db.sh
#
# 需要以 root 或具备 sudo 的账号运行（通过 runuser/su 切换到 postgres）。
# 完成后请把同样的连接串写入 /etc/image-web/image-web.env：
#   IMAGE_WEB_DATABASE_URL=postgresql://USER:PASSWORD@127.0.0.1:5432/DBNAME
set -euo pipefail

DB_NAME="${DB_NAME:-imageweb}"
DB_USER="${DB_USER:-imageweb}"
DB_PASSWORD="${DB_PASSWORD:-imageweb_dev_pw}"
PG_HOST="${PG_HOST:-127.0.0.1}"
PG_PORT="${PG_PORT:-5432}"

if [ "$(id -u)" -ne 0 ]; then
  echo "请以 root 运行：sudo $0" >&2
  exit 1
fi

as_postgres() {
  if command -v runuser >/dev/null 2>&1; then
    runuser -u postgres -- "$@"
  else
    su postgres -c "$(printf '%q ' "$@")"
  fi
}

echo "==> 检查 PostgreSQL 服务"
systemctl is-active --quiet postgresql || {
  echo "PostgreSQL 未运行，请先 systemctl start postgresql" >&2
  exit 1
}

echo "==> 创建角色 ${DB_USER}（已存在则更新密码）"
as_postgres psql -v ON_ERROR_STOP=1 -tAc \
  "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'" | grep -q 1 || \
  as_postgres psql -v ON_ERROR_STOP=1 -c \
    "CREATE ROLE \"${DB_USER}\" LOGIN PASSWORD '${DB_PASSWORD}'"

as_postgres psql -v ON_ERROR_STOP=1 -c \
  "ALTER ROLE \"${DB_USER}\" WITH LOGIN PASSWORD '${DB_PASSWORD}'"

echo "==> 创建数据库 ${DB_NAME}（已存在则跳过）"
as_postgres psql -v ON_ERROR_STOP=1 -tAc \
  "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1 || \
  as_postgres createdb -O "${DB_USER}" "${DB_NAME}"

echo "==> 验证连接"
PGPASSWORD="${DB_PASSWORD}" psql -h "${PG_HOST}" -p "${PG_PORT}" -U "${DB_USER}" -d "${DB_NAME}" \
  -tAc "SELECT current_database(), current_user"

echo
echo "完成。请确认 /etc/image-web/image-web.env 中："
echo "  IMAGE_WEB_DATABASE_URL=postgresql://${DB_USER}:${DB_PASSWORD}@${PG_HOST}:${PG_PORT}/${DB_NAME}"
