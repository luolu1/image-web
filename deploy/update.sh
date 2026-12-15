#!/usr/bin/env bash
# image-web 一键更新脚本
#
# 拉取最新代码后按当前部署方式原地升级，数据、配置与虚拟环境均保留：
#   - 原生部署（systemd）：复用已有 .venv，只更新依赖并重启服务，不会用系统旧 Python 重建环境
#   - Docker 部署：重新构建镜像并滚动重启容器
#
# 用法：
#   cd /opt/image-web && sudo ./deploy/update.sh
#   sudo ./deploy/update.sh --dir /srv/image-web --branch main
#   sudo APP_DIR=/opt/image-web SERVICE_NAME=image-web ./deploy/update.sh
#
# 更新后做健康检查；若未就绪会自动回滚到更新前的提交并重启。
# 兼容 docker-compose 1.x（自动绕开其 ContainerConfig 重建缺陷）。重复执行是安全的。
set -euo pipefail

# 更新过程会 git reset --hard，若继续执行原文件，bash 可能读到被替换后的内容。
# 先把自己复制到临时文件再执行，保证全程运行同一份代码。
if [ -z "${_IW_UPDATE_SELF:-}" ]; then
  _IW_APP_DIR="${APP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
  _IW_SELF_COPY="$(mktemp /tmp/image-web-update.XXXXXXXX.sh)"
  cp "${BASH_SOURCE[0]}" "$_IW_SELF_COPY"
  APP_DIR="$_IW_APP_DIR" _IW_UPDATE_SELF="$_IW_SELF_COPY" \
    exec bash "$_IW_SELF_COPY" "$@"
fi
trap 'rm -f "$_IW_UPDATE_SELF"' EXIT

APP_DIR="${APP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BRANCH="${BRANCH:-main}"
SERVICE_NAME="${SERVICE_NAME:-image-web}"
COMPOSE_PROJECT="${COMPOSE_PROJECT:-image-web}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-90}"
PORT_OVERRIDE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) APP_DIR="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --service) SERVICE_NAME="$2"; shift 2 ;;
    --port) PORT_OVERRIDE="$2"; shift 2 ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 1 ;;
  esac
done

log() { printf '\n==> %s\n' "$*"; }
warn() { printf '提示：%s\n' "$*"; }
die() { printf '错误：%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "请以 root 运行：sudo $0"
[ -d "$APP_DIR" ] || die "目录不存在：$APP_DIR"
cd "$APP_DIR"

# ---------------------------------------------------------------------------
# 1. 备份当前版本，拉取最新代码
# ---------------------------------------------------------------------------
PREV_COMMIT=""
if [ -d .git ]; then
  PREV_COMMIT="$(git rev-parse HEAD 2>/dev/null || true)"
  command -v git >/dev/null 2>&1 || die "未安装 git，无法拉取更新"
  log "拉取最新代码（分支 $BRANCH）"
  git remote get-url origin >/dev/null 2>&1 || die "未配置 git 远端 origin"
  if ! git diff --quiet || ! git diff --cached --quiet; then
    STASH_NAME="image-web-update-$(date +%Y%m%d%H%M%S)"
    warn "检测到本地修改，已暂存为 $STASH_NAME（可用 git stash list 找回）"
    git stash push -u -m "$STASH_NAME" >/dev/null
  fi
  git fetch --prune origin "$BRANCH"
  git checkout -q "$BRANCH" 2>/dev/null || git checkout -q -b "$BRANCH" "origin/$BRANCH"
  git reset --hard "origin/$BRANCH" >/dev/null
  log "代码已更新：${PREV_COMMIT:0:7} -> $(git rev-parse --short HEAD)"
else
  warn "当前目录不是 git 仓库，跳过拉取，仅按本地代码更新依赖并重启"
fi

if [ -f requirements.txt ] && [ -f app/main.py ]; then :; else
  die "目录结构异常（缺少 requirements.txt 或 app/main.py）"
fi

# ---------------------------------------------------------------------------
# 2. 识别部署方式
# ---------------------------------------------------------------------------
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
HAS_UNIT=0
if [ -f "$UNIT_PATH" ]; then
  UNIT_DIR="$(systemctl show -p WorkingDirectory --value "$SERVICE_NAME" 2>/dev/null || true)"
  if [ "$UNIT_DIR" = "$APP_DIR" ]; then
    HAS_UNIT=1
  elif [ -n "$UNIT_DIR" ]; then
    warn "存在服务 $SERVICE_NAME 但工作目录为 $UNIT_DIR，与 $APP_DIR 不一致，忽略该服务"
  fi
fi

has_compose() {
  if docker compose version >/dev/null 2>&1; then echo "docker compose";
  elif command -v docker-compose >/dev/null 2>&1; then echo "docker-compose";
  fi
}

COMPOSE=""
if [ "$HAS_UNIT" = "0" ] && [ -f docker-compose.yml ] && command -v docker >/dev/null 2>&1; then
  COMPOSE="$(has_compose || true)"
fi

MODE=""
if [ "$HAS_UNIT" = "1" ]; then
  MODE="systemd"
elif [ -n "$COMPOSE" ]; then
  MODE="docker"
else
  die "未识别到部署方式。请先用 deploy/install.sh（原生）或 deploy/docker-install.sh（容器）安装"
fi
log "部署方式：$MODE"

# ---------------------------------------------------------------------------
# 3. 健康检查端口
# ---------------------------------------------------------------------------
resolve_port() {
  local env_file="$1" key="$2" fallback="$3" value=""
  if [ -n "$PORT_OVERRIDE" ]; then echo "$PORT_OVERRIDE"; return; fi
  if [ -f "$env_file" ]; then
    value="$(sed -n "s/^${key}=//p" "$env_file" | head -1)"
  fi
  echo "${value:-$fallback}"
}

wait_healthy() {
  local url="$1" label="$2"
  local i=0
  while [ "$i" -lt "$HEALTH_TIMEOUT" ]; do
    if curl -fsS "$url" >/dev/null 2>&1; then
      log "$label 健康检查通过：$url"
      return 0
    fi
    i=$((i + 1))
    sleep 1
  done
  return 1
}

wait_db_healthy() {
  local i=0 cid status
  while [ "$i" -lt "$HEALTH_TIMEOUT" ]; do
    cid="$(docker ps -aq \
      --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}" \
      --filter "label=com.docker.compose.service=db" | head -1)"
    if [ -n "$cid" ]; then
      status="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" 2>/dev/null || true)"
      if [ "$status" = "healthy" ]; then
        log "数据库容器健康检查通过"
        return 0
      fi
    fi
    i=$((i + 1))
    sleep 1
  done
  return 1
}

# ---------------------------------------------------------------------------
# 4a. 原生部署：复用已有 venv，绝不因系统 Python 版本而降级/重建
# ---------------------------------------------------------------------------
pick_python() {
  local candidate
  for candidate in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        echo "$candidate"
        return 0
      fi
    fi
  done
  return 1
}

update_systemd() {
  local env_file="/etc/${SERVICE_NAME}/${SERVICE_NAME}.env"
  local port url user

  if [ -x .venv/bin/python ]; then
    log "复用已有虚拟环境：$(.venv/bin/python -V 2>&1)"
  else
    local py
    py="$(pick_python || true)"
    [ -n "$py" ] || die "需要 Python 3.10 及以上，未找到可用解释器；请安装 python3.10+ 后重试"
    log "未找到 .venv，使用 $("$py" -V 2>&1) 创建"
    "$py" -m venv .venv || die "创建虚拟环境失败（可能需要安装 python3-venv）"
  fi

  log "更新 Python 依赖"
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt

  user="$(systemctl show -p User --value "$SERVICE_NAME" 2>/dev/null || true)"
  if [ -n "$user" ] && id "$user" >/dev/null 2>&1; then
    chown -R "$user":"$(id -gn "$user")" "$APP_DIR/.venv" 2>/dev/null || true
    mkdir -p "$APP_DIR/data"
    chown -R "$user":"$(id -gn "$user")" "$APP_DIR/data" 2>/dev/null || true
  fi

  port="$(resolve_port "$env_file" IMAGE_WEB_PORT 8000)"
  url="http://127.0.0.1:${port}/healthz"

  log "重启服务 $SERVICE_NAME"
  systemctl restart "$SERVICE_NAME"
  if wait_healthy "$url" "服务"; then
    return 0
  fi

  systemctl --no-pager status "$SERVICE_NAME" || true
  journalctl -u "$SERVICE_NAME" -n 40 --no-pager || true
  if [ -n "$PREV_COMMIT" ]; then
    log "健康检查失败，回滚到 ${PREV_COMMIT:0:7}"
    git reset --hard "$PREV_COMMIT" >/dev/null
    .venv/bin/pip install -q -r requirements.txt || true
    systemctl restart "$SERVICE_NAME" || true
    wait_healthy "$url" "回滚后的服务" || warn "回滚后仍未就绪，请检查 journalctl -u $SERVICE_NAME"
  fi
  die "更新失败"
}

# ---------------------------------------------------------------------------
# 4b. 容器部署：重建镜像并重启，保留数据目录
# ---------------------------------------------------------------------------
update_docker() {
  local env_file="$APP_DIR/.env"
  local port url compose_v2=0
  [ -f "$env_file" ] || die "缺少 .env，无法确定容器配置；请先运行 deploy/docker-install.sh"

  if [ "$COMPOSE" = "docker compose" ]; then
    compose_v2=1
  fi

  port="$(resolve_port "$env_file" IMAGE_WEB_PORT 8000)"
  url="http://127.0.0.1:${port}/healthz"

  mkdir -p "$APP_DIR/data" "$APP_DIR/db-data"
  chmod 777 "$APP_DIR/data" "$APP_DIR/db-data" 2>/dev/null || true

  if [ "$compose_v2" = "0" ]; then
    # docker-compose 1.x 重建容器会读旧镜像的 ContainerConfig，新版 Docker 已不返回该字段，
    # 直接 up 会抛 KeyError。先移除本项目容器（数据在 ./data 与 ./db-data 中，不受影响）。
    log "检测到 docker-compose 1.x，先移除旧容器以避开 ContainerConfig 缺陷"
    STALE_IDS="$(docker ps -aq --filter "label=com.docker.compose.project=${COMPOSE_PROJECT}")"
    if [ -n "$STALE_IDS" ]; then
      docker rm -f $STALE_IDS >/dev/null 2>&1 || true
    fi
  fi

  log "启动数据库容器"
  $COMPOSE -p "$COMPOSE_PROJECT" up -d --build db
  if ! wait_db_healthy; then
    $COMPOSE -p "$COMPOSE_PROJECT" logs --tail 40 db || true
    warn "数据库未在预期时间内就绪，继续尝试启动应用"
  fi

  log "重建镜像并重启应用容器（$COMPOSE）"
  $COMPOSE -p "$COMPOSE_PROJECT" up -d --build web

  if wait_healthy "$url" "容器"; then
    return 0
  fi

  $COMPOSE -p "$COMPOSE_PROJECT" ps || true
  $COMPOSE -p "$COMPOSE_PROJECT" logs --tail 60 web || true
  if [ -n "$PREV_COMMIT" ]; then
    log "健康检查失败，回滚到 ${PREV_COMMIT:0:7}"
    git reset --hard "$PREV_COMMIT" >/dev/null
    $COMPOSE -p "$COMPOSE_PROJECT" up -d --build web || true
    wait_healthy "$url" "回滚后的容器" || warn "回滚后仍未就绪，请查看容器日志"
  fi
  die "更新失败"
}

case "$MODE" in
  systemd) update_systemd ;;
  docker) update_docker ;;
esac

# ---------------------------------------------------------------------------
# 5. 结果
# ---------------------------------------------------------------------------
PORT_SHOWN="$(resolve_port "/etc/${SERVICE_NAME}/${SERVICE_NAME}.env" IMAGE_WEB_PORT 8000)"
[ "$MODE" = "docker" ] && PORT_SHOWN="$(resolve_port "$APP_DIR/.env" IMAGE_WEB_PORT 8000)"
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
log "更新完成"
cat <<EOF

  部署方式   ${MODE}
  版本       $(git rev-parse --short HEAD 2>/dev/null || echo '未知')$( [ -n "$PREV_COMMIT" ] && echo "（更新前 $(echo "$PREV_COMMIT" | cut -c1-7)）" )
  访问地址   http://${IP:-127.0.0.1}:${PORT_SHOWN}
EOF
if [ "$MODE" = "systemd" ]; then
  echo "  日志       journalctl -u ${SERVICE_NAME} -f"
  echo "  虚拟环境   ${APP_DIR}/.venv（已保留，未重建）"
else
  echo "  日志       ${COMPOSE} -p ${COMPOSE_PROJECT} logs -f web"
fi
echo
