#!/usr/bin/env bash
# 启动镜像托管平台（开发/手动运行）。生产环境用 systemd：systemctl start image-web
#
# 配置来源（优先级从低到高）：内置默认值 < /etc/image-web/image-web.env < 环境变量。
# 用 IMAGE_WEB_CONFIG 可指定其它配置文件路径。
#
# 用法：
#   ./run.sh                                  # 读取配置文件（默认 0.0.0.0:8000）
#   IMAGE_WEB_PORT=8080 ./run.sh              # 环境变量覆盖端口
#   IMAGE_WEB_CONFIG=./dev.env ./run.sh       # 使用自定义配置文件
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "未找到虚拟环境，正在创建..."
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

exec .venv/bin/python -m app.serve "$@"
