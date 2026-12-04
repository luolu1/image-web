"""PostgreSQL 访问层：连接池 + 建表。

连接池在应用启动时打开，每个请求借出一条连接，用完归还。
所有 SQL 使用 psycopg 的 ``%s`` 占位符。
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

logger = logging.getLogger("image_web.db")

SCHEMA = """
-- 存储池：镜像文件的物理存放目录
CREATE TABLE IF NOT EXISTS storage_pools (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    path        TEXT NOT NULL,
    is_default  BOOLEAN NOT NULL DEFAULT FALSE,
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_storage_pools_path ON storage_pools (path);
CREATE UNIQUE INDEX IF NOT EXISTS uq_storage_pools_name ON storage_pools (name);
-- 同一时刻最多只有一个默认池
CREATE UNIQUE INDEX IF NOT EXISTS uq_storage_pools_default
    ON storage_pools (is_default) WHERE is_default;

CREATE TABLE IF NOT EXISTS users (
    id                   SERIAL PRIMARY KEY,
    email                TEXT NOT NULL,
    name                 TEXT NOT NULL,
    department           TEXT NOT NULL DEFAULT '',
    password_hash        TEXT NOT NULL,
    role                 TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    is_active            BOOLEAN NOT NULL DEFAULT TRUE,
    must_change_password BOOLEAN NOT NULL DEFAULT FALSE,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at        TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_lower ON users (lower(email));

CREATE TABLE IF NOT EXISTS images (
    id                SERIAL PRIMARY KEY,
    owner_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    original_filename TEXT NOT NULL,
    stored_filename   TEXT NOT NULL UNIQUE,
    size_bytes        BIGINT NOT NULL,
    md5               TEXT NOT NULL,
    sha256            TEXT NOT NULL,
    os_name           TEXT NOT NULL DEFAULT '',
    os_version        TEXT NOT NULL DEFAULT '',
    architecture      TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    uploaded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    download_count    BIGINT NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_images_owner ON images(owner_id);
CREATE INDEX IF NOT EXISTS idx_images_uploaded ON images(uploaded_at DESC);
CREATE INDEX IF NOT EXISTS idx_images_md5 ON images(md5);

-- 断点续传会话：记录一次分块上传的元数据与状态
CREATE TABLE IF NOT EXISTS upload_sessions (
    id                TEXT PRIMARY KEY,
    owner_id          INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    original_filename TEXT NOT NULL,
    total_size        BIGINT NOT NULL,
    chunk_size        INTEGER NOT NULL,
    total_chunks      INTEGER NOT NULL,
    os_name           TEXT NOT NULL DEFAULT '',
    os_version        TEXT NOT NULL DEFAULT '',
    architecture      TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'uploading'
                      CHECK (status IN ('uploading', 'completed', 'cancelled')),
    image_id          INTEGER REFERENCES images(id) ON DELETE SET NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_upload_sessions_owner ON upload_sessions(owner_id);
CREATE INDEX IF NOT EXISTS idx_upload_sessions_status ON upload_sessions(status, updated_at);

-- 存量库迁移：镜像/上传会话归属的存储池
ALTER TABLE images ADD COLUMN IF NOT EXISTS pool_id INTEGER REFERENCES storage_pools(id) ON DELETE SET NULL;
ALTER TABLE upload_sessions ADD COLUMN IF NOT EXISTS pool_id INTEGER REFERENCES storage_pools(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_images_pool ON images(pool_id);
"""

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            conninfo=config.DATABASE_URL,
            min_size=config.DB_POOL_MIN,
            max_size=config.DB_POOL_MAX,
            timeout=config.DB_CONNECT_TIMEOUT,
            kwargs={"row_factory": dict_row, "autocommit": False},
            open=False,
        )
    return _pool


def open_pool() -> None:
    pool = get_pool()
    if pool.closed:
        pool.open()
    # 尽早暴露连接错误
    pool.wait(timeout=config.DB_CONNECT_TIMEOUT)
    logger.info("数据库连接池已就绪（min=%s max=%s）", config.DB_POOL_MIN, config.DB_POOL_MAX)


def close_pool() -> None:
    global _pool
    if _pool is not None and not _pool.closed:
        _pool.close()
    _pool = None


@contextmanager
def get_db() -> Iterator[psycopg.Connection]:
    """借出一条连接；正常结束提交，异常回滚。"""
    pool = get_pool()
    with pool.connection() as conn:
        yield conn


def init_db() -> None:
    config.ensure_dirs()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute("SELECT id FROM storage_pools ORDER BY is_default DESC, id LIMIT 1")
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    """INSERT INTO storage_pools (name, path, is_default, is_active, created_at)
                       VALUES (%s, %s, TRUE, TRUE, now())""",
                    ("默认存储池", str(config.UPLOAD_DIR)),
                )
                cur.execute("SELECT id FROM storage_pools ORDER BY id DESC LIMIT 1")
                row = cur.fetchone()
                logger.info("已创建默认存储池：%s", config.UPLOAD_DIR)
            elif not _has_default(cur):
                cur.execute("UPDATE storage_pools SET is_default = TRUE WHERE id = %s", (row["id"],))
            default_id = int(row["id"])
            cur.execute("UPDATE images SET pool_id = %s WHERE pool_id IS NULL", (default_id,))
            cur.execute("UPDATE upload_sessions SET pool_id = %s WHERE pool_id IS NULL", (default_id,))
        conn.commit()
    logger.info("数据库结构已就绪")


def _has_default(cur: psycopg.Cursor) -> bool:
    cur.execute("SELECT 1 FROM storage_pools WHERE is_default LIMIT 1")
    return cur.fetchone() is not None


def fetch_all(conn: psycopg.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def fetch_one(conn: psycopg.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()
