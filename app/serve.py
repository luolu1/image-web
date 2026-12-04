"""生产启动入口：读取配置文件/环境变量，配置日志，启动 uvicorn。

用法：
    .venv/bin/python -m app.serve
    IMAGE_WEB_HOST=0.0.0.0 IMAGE_WEB_PORT=8080 .venv/bin/python -m app.serve

配置优先级：内置默认值 < 配置文件 < 环境变量。
配置文件默认 ``/etc/image-web/image-web.env``，可用 ``IMAGE_WEB_CONFIG`` 覆盖。

日志：
- 默认输出到 stdout/stderr，由 systemd/journald 收集（``journalctl -u image-web``）。
- 若配置 ``IMAGE_WEB_LOG_FILE``，额外写入该文件（自动轮转）。
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

import uvicorn

from . import config

LOG_FORMAT = "%(asctime)s %(levelname)-8s [%(name)s] %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging() -> None:
    level = getattr(logging, config.LOG_LEVEL, logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    for handler in list(root.handlers):
        root.removeHandler(handler)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    # 容器/systemd 场景下 stdout 由 journald 接管
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    root.addHandler(stream)

    if config.LOG_FILE:
        path = Path(config.LOG_FILE).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            path,
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    # uvicorn 自身的日志统一走同一格式
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True

    logging.getLogger("image_web").info(
        "配置来源：配置文件=%s 监听=%s:%s workers=%s 日志级别=%s 日志文件=%s",
        config.CONFIG_FILE or "（未找到，使用默认值/环境变量）",
        config.HOST,
        config.PORT,
        config.WORKERS,
        config.LOG_LEVEL,
        config.LOG_FILE or "（仅 stdout）",
    )


def main() -> None:
    setup_logging()
    config.ensure_dirs()

    # 单 worker 时直接传 app 对象；多 worker 需传导入字符串以便子进程重新导入
    if config.WORKERS > 1:
        target = "app.main:app"
    else:
        from .main import app as target  # noqa: PLC0415

    uvicorn.run(
        target,
        host=config.HOST,
        port=config.PORT,
        workers=config.WORKERS if config.WORKERS > 1 else None,
        proxy_headers=True,
        forwarded_allow_ips=config.FORWARDED_ALLOW_IPS,
        server_header=False,
        log_config=None,
        log_level=config.LOG_LEVEL.lower(),
        access_log=True,
    )


if __name__ == "__main__":
    main()
