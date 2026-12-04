"""运行配置。

优先级（从低到高）：内置默认值 < 配置文件 < 环境变量。
配置文件默认读取 ``/etc/image-web/image-web.env``，可用
``IMAGE_WEB_CONFIG`` 指定其它路径；文件格式为 ``KEY=VALUE``，一行一项，
``#`` 开头为注释。环境变量与配置文件使用相同的键名。
"""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_FILE = Path("/etc/image-web/image-web.env")

# --------------------------------------------------------------------------
# 配置文件解析
# --------------------------------------------------------------------------
def _load_config_file() -> tuple[dict[str, str], Path | None]:
    """读取 KEY=VALUE 配置文件。找不到文件时返回空字典，不报错。"""
    raw_path = os.environ.get("IMAGE_WEB_CONFIG", str(DEFAULT_CONFIG_FILE))
    path = Path(raw_path).expanduser()
    if not path.is_file():
        return {}, None
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, path
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values, path


_FILE_VALUES, CONFIG_FILE = _load_config_file()


def _raw(name: str, default: str | None = None) -> str | None:
    """取值：环境变量优先，其次配置文件，最后默认值。"""
    if name in os.environ:
        return os.environ[name]
    if name in _FILE_VALUES:
        return _FILE_VALUES[name]
    return default


def _int_value(name: str, default: int) -> int:
    raw = _raw(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _bool_value(name: str, default: bool) -> bool:
    raw = _raw(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _str_value(name: str, default: str) -> str:
    raw = _raw(name)
    return default if raw is None else str(raw)


# --------------------------------------------------------------------------
# 监听与日志
# --------------------------------------------------------------------------
HOST = _str_value("IMAGE_WEB_HOST", "0.0.0.0")
PORT = _int_value("IMAGE_WEB_PORT", 8000)
WORKERS = _int_value("IMAGE_WEB_WORKERS", 1)
FORWARDED_ALLOW_IPS = _str_value("IMAGE_WEB_FORWARDED_ALLOW_IPS", "127.0.0.1")
LOG_LEVEL = _str_value("IMAGE_WEB_LOG_LEVEL", "INFO").upper()
# 额外写入的日志文件；留空表示只输出到 stdout（由 systemd/journald 收集）
LOG_FILE = _str_value("IMAGE_WEB_LOG_FILE", "").strip()

# --------------------------------------------------------------------------
# 路径
# --------------------------------------------------------------------------
DATA_DIR = Path(_str_value("IMAGE_WEB_DATA_DIR", str(BASE_DIR / "data"))).expanduser().resolve()
UPLOAD_DIR = DATA_DIR / "uploads"
# 断点续传的分块临时目录（未完成的分片拼接前存放于此）
CHUNK_DIR = DATA_DIR / "chunks"
SECRET_FILE = DATA_DIR / "secret_key"
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

# --------------------------------------------------------------------------
# 数据库（PostgreSQL）
# --------------------------------------------------------------------------
DATABASE_URL = _str_value(
    "IMAGE_WEB_DATABASE_URL",
    "postgresql://imageweb:imageweb_dev_pw@127.0.0.1:5432/imageweb",
)
DB_POOL_MIN = _int_value("IMAGE_WEB_DB_POOL_MIN", 1)
DB_POOL_MAX = _int_value("IMAGE_WEB_DB_POOL_MAX", 10)
DB_CONNECT_TIMEOUT = _int_value("IMAGE_WEB_DB_CONNECT_TIMEOUT", 10)

# --------------------------------------------------------------------------
# 站点
# --------------------------------------------------------------------------
APP_NAME = _str_value("IMAGE_WEB_APP_NAME", "镜像托管平台")
APP_SUBTITLE = _str_value("IMAGE_WEB_APP_SUBTITLE", "操作系统镜像上传与分发")

DEFAULT_ADMIN_EMAIL = _str_value("IMAGE_WEB_ADMIN_EMAIL", "admin@example.com")
DEFAULT_ADMIN_PASSWORD = _str_value("IMAGE_WEB_ADMIN_PASSWORD", "ChangeMe123!")
DEFAULT_ADMIN_NAME = _str_value("IMAGE_WEB_ADMIN_NAME", "系统管理员")
DEFAULT_ADMIN_DEPARTMENT = _str_value("IMAGE_WEB_ADMIN_DEPARTMENT", "信息中心")

# 单个镜像大小上限，默认 20 GiB
MAX_UPLOAD_BYTES = _int_value("IMAGE_WEB_MAX_UPLOAD_BYTES", 20 * 1024**3)
# 上传目录至少保留的可用空间，默认 1 GiB
MIN_FREE_BYTES = _int_value("IMAGE_WEB_MIN_FREE_BYTES", 1024**3)
# 断点续传分块大小，默认 8 MiB
CHUNK_SIZE = _int_value("IMAGE_WEB_CHUNK_SIZE", 8 * 1024**2)
# 未完成的上传会话保留时长（小时），超时后由清理逻辑删除
UPLOAD_SESSION_TTL_HOURS = _int_value("IMAGE_WEB_UPLOAD_SESSION_TTL_HOURS", 48)
# 会话有效期，默认 12 小时
SESSION_MAX_AGE = _int_value("IMAGE_WEB_SESSION_MAX_AGE", 12 * 3600)
# 每页条数
PER_PAGE = _int_value("IMAGE_WEB_PER_PAGE", 20)

ALLOW_REGISTRATION = _bool_value("IMAGE_WEB_ALLOW_REGISTRATION", True)
COOKIE_SECURE = _bool_value("IMAGE_WEB_COOKIE_SECURE", False)
DISPLAY_TZ_NAME = _str_value("IMAGE_WEB_DISPLAY_TZ", "Asia/Shanghai")

try:
    DISPLAY_TZ = ZoneInfo(DISPLAY_TZ_NAME)
except ZoneInfoNotFoundError:  # pragma: no cover - 取决于系统时区库
    DISPLAY_TZ = timezone.utc
    DISPLAY_TZ_NAME = "UTC"


def ensure_dirs() -> None:
    for path in (DATA_DIR, UPLOAD_DIR, CHUNK_DIR):
        path.mkdir(parents=True, exist_ok=True)


def load_secret() -> str:
    """读取会话签名密钥，首次启动时生成并写入 0600 文件。"""
    env_secret = _raw("IMAGE_WEB_SECRET_KEY")
    if env_secret:
        return env_secret
    ensure_dirs()
    if SECRET_FILE.exists():
        value = SECRET_FILE.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_urlsafe(48)
    SECRET_FILE.write_text(value, encoding="utf-8")
    try:
        SECRET_FILE.chmod(0o600)
    except OSError:
        pass
    return value


def to_local(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(DISPLAY_TZ)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
