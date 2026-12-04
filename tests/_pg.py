"""测试辅助：为每次运行创建独立的 PostgreSQL schema，互不干扰。

用法：
    from _pg import test_dsn, drop_schema
    dsn, schema = test_dsn()   # 作为 IMAGE_WEB_DATABASE_URL 传给子进程
    ...
    drop_schema(schema)

默认复用 ``imageweb_test`` 数据库（role=imageweb 拥有它，因此可以建 schema），
可用环境变量 ``IMAGE_WEB_TEST_DATABASE_URL`` 覆盖基础连接串。
"""
from __future__ import annotations

import os
import secrets

import psycopg

BASE_DSN = os.environ.get(
    "IMAGE_WEB_TEST_DATABASE_URL",
    "postgresql://imageweb:imageweb_dev_pw@127.0.0.1:5432/imageweb_test",
)


def test_dsn() -> tuple[str, str]:
    """建一个空 schema，返回 (带 search_path 的 DSN, schema 名)。"""
    schema = "t_" + secrets.token_hex(8)
    with psycopg.connect(BASE_DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f'CREATE SCHEMA "{schema}"')
    sep = "&" if "?" in BASE_DSN else "?"
    dsn = f"{BASE_DSN}{sep}options=-csearch_path%3D{schema}"
    return dsn, schema


def drop_schema(schema: str) -> None:
    try:
        with psycopg.connect(BASE_DSN, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    except Exception:
        pass
