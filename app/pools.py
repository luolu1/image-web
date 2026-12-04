"""存储池：镜像文件的物理存放目录。

一个存储池对应磁盘上的一个绝对路径目录。镜像记录通过 ``images.pool_id``
关联到池，下载/删除时按池解析真实路径；未关联（历史数据）回退到默认池。

安全约束：
- 池路径必须是绝对路径、不含 ``..``、不能是根目录；
- 新增池前做可写探测，避免配置出无法写入的目录；
- 解析路径时校验最终文件仍位于池目录内部，阻断符号链接逃逸。
"""
from __future__ import annotations

import logging
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, db

logger = logging.getLogger("image_web.pools")

_PROBE_PREFIX = ".imageweb-probe-"


class PoolError(Exception):
    """存储池配置错误，消息可直接展示给用户。"""


@dataclass
class DiskUsage:
    total: int
    used: int
    free: int


@dataclass
class Pool:
    id: int
    name: str
    path: str
    is_default: bool
    is_active: bool
    created_at: Any = None

    @property
    def directory(self) -> Path:
        return Path(self.path)

    @property
    def label(self) -> str:
        return "默认存储池" if self.is_default else self.name


def _row_to_pool(row: dict[str, Any]) -> Pool:
    return Pool(
        id=int(row["id"]),
        name=str(row["name"]),
        path=str(row["path"]),
        is_default=bool(row["is_default"]),
        is_active=bool(row["is_active"]),
        created_at=row.get("created_at"),
    )


def list_pools(*, active_only: bool = False) -> list[Pool]:
    sql = "SELECT * FROM storage_pools"
    if active_only:
        sql += " WHERE is_active = TRUE"
    sql += " ORDER BY is_default DESC, id ASC"
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return [_row_to_pool(row) for row in cur.fetchall()]


def get_pool(pool_id: int | None) -> Pool | None:
    if pool_id is None:
        return default_pool()
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM storage_pools WHERE id = %s", (pool_id,))
            row = cur.fetchone()
    return _row_to_pool(row) if row else None


def default_pool() -> Pool | None:
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM storage_pools WHERE is_default = TRUE ORDER BY id LIMIT 1")
            row = cur.fetchone()
            if row is None:
                cur.execute("SELECT * FROM storage_pools ORDER BY id LIMIT 1")
                row = cur.fetchone()
    return _row_to_pool(row) if row else None


def pool_dir(pool: Pool | None) -> Path:
    """池目录；池不存在时回退到全局上传目录。"""
    return pool.directory if pool is not None else config.UPLOAD_DIR


def resolve_image_path(stored_filename: str, pool_id: int | None = None) -> Path | None:
    """解析镜像文件的绝对路径，校验不存在目录逃逸，且文件必须存在。"""
    if not stored_filename or "/" in stored_filename or "\\" in stored_filename:
        return None
    pool = get_pool(pool_id)
    root = pool_dir(pool).resolve()
    try:
        path = (root / stored_filename).resolve()
    except OSError:
        return None
    if path != root and root not in path.parents:
        return None
    return path if path.is_file() else None


def ensure_pool_dir(pool: Pool) -> Path:
    directory = pool.directory
    directory.mkdir(parents=True, exist_ok=True)
    return directory


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------
def normalize_path(raw: Any) -> str:
    """把用户输入整理为规范的绝对路径字符串；不合法时抛 PoolError。"""
    text = str(raw or "").strip()
    if not text:
        raise PoolError("存储路径不能为空")
    if len(text) > 1000:
        raise PoolError("存储路径过长（最多 1000 字符）")
    text = text.replace("\\", "/")
    if ".." in Path(text).parts:
        raise PoolError("存储路径不能包含 “..”")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise PoolError("存储路径必须是绝对路径，例如 /mnt/images")
    if path == Path("/"):
        raise PoolError("不能直接使用根目录作为存储池")
    return str(path)


def probe_writable(path: Path) -> None:
    """试写一个临时文件，确认目录可创建且可写。"""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        raise PoolError(f"没有权限创建目录 {path}")
    except OSError as exc:
        raise PoolError(f"无法创建目录 {path}：{exc.strerror or exc}")
    probe = path / f"{_PROBE_PREFIX}{uuid.uuid4().hex}"
    try:
        with open(probe, "wb") as fh:
            fh.write(b"ok")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        raise PoolError(f"目录不可写 {path}：{exc.strerror or exc}")
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def validate_new(raw_path: Any, *, name: str, exclude_id: int | None = None) -> tuple[str, str]:
    """校验新增/改名参数，返回 (名称, 规范化路径)。"""
    clean_name = str(name or "").strip()
    if not clean_name:
        clean_name = "存储池"
    if len(clean_name) > 60:
        raise PoolError("存储池名称最多 60 个字符")
    path = normalize_path(raw_path)
    probe_writable(Path(path))

    params: list[Any] = [clean_name]
    sql = "SELECT id, path FROM storage_pools WHERE name = %s"
    if exclude_id is not None:
        sql += " AND id != %s"
        params.append(exclude_id)
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            if cur.fetchone():
                raise PoolError("已存在同名存储池")
            params2: list[Any] = [path]
            sql2 = "SELECT id FROM storage_pools WHERE path = %s"
            if exclude_id is not None:
                sql2 += " AND id != %s"
                params2.append(exclude_id)
            cur.execute(sql2, params2)
            if cur.fetchone():
                raise PoolError("该存储路径已被其他存储池使用")
    return clean_name, path


# --------------------------------------------------------------------------
# 用量
# --------------------------------------------------------------------------
def usage(pool: Pool, *, image_bytes: int = 0, image_count: int = 0) -> dict[str, Any]:
    """返回池容量信息：数据库统计、磁盘总量/可用量。"""
    total = free = used = 0
    try:
        probe = shutil.disk_usage(pool.directory if pool.directory.exists() else pool.directory.parent)
        total, used, free = int(probe.total), int(probe.used), int(probe.free)
    except OSError:
        pass
    return {
        "pool": pool,
        "image_count": int(image_count),
        "image_bytes": int(image_bytes),
        "disk_total": total,
        "disk_used": used,
        "disk_free": free,
        "exists": pool.directory.exists(),
    }


def disk_usage_for(pool: Pool) -> DiskUsage:
    directory = pool.directory
    probe = directory if directory.exists() else directory.parent
    try:
        total, used, free = shutil.disk_usage(probe)
    except OSError:
        return DiskUsage(0, 0, 0)
    return DiskUsage(int(total), int(used), int(free))


def disk_free(*, fallback: Path | None = None) -> int:
    pool = default_pool()
    target = pool_dir(pool)
    try:
        return int(shutil.disk_usage(target).free)
    except OSError:
        if fallback is not None:
            try:
                return int(shutil.disk_usage(fallback).free)
            except OSError:
                return 0
        return 0


def pick_upload_pool(requested_id: int | None) -> Pool:
    """选择上传落地的池：显式指定且可用则用之，否则用默认池。"""
    pool = get_pool(requested_id) if requested_id else None
    if pool is None or not pool.is_active:
        pool = default_pool()
    if pool is None:
        raise PoolError("系统尚未配置任何存储池，请联系管理员")
    ensure_pool_dir(pool)
    return pool


def create_pool(name: str, raw_path: Any) -> int:
    clean_name, path = validate_new(raw_path, name=name)
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO storage_pools (name, path, is_default, is_active, created_at)
                   VALUES (%s, %s, FALSE, TRUE, now()) RETURNING id""",
                (clean_name, path),
            )
            pool_id = int(cur.fetchone()["id"])
    logger.info("新增存储池 #%s %s -> %s", pool_id, clean_name, path)
    return pool_id


def update_pool(pool_id: int, *, name: str, is_active: bool) -> None:
    """更新存储池的名称与启用状态；存储路径创建后不可修改。"""
    pool = get_pool(pool_id)
    if pool is None:
        raise PoolError("存储池不存在")
    if not is_active and pool.is_default:
        raise PoolError("默认存储池不能停用")

    clean_name = str(name or "").strip() or "存储池"
    if len(clean_name) > 60:
        raise PoolError("存储池名称最多 60 个字符")
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM storage_pools WHERE name = %s AND id != %s",
                (clean_name, pool_id),
            )
            if cur.fetchone():
                raise PoolError("已存在同名存储池")
            cur.execute(
                "UPDATE storage_pools SET name = %s, is_active = %s WHERE id = %s",
                (clean_name, is_active, pool_id),
            )
    logger.info("更新存储池 #%s 名称=%s 启用=%s（路径保持 %s）", pool_id, clean_name, is_active, pool.path)


def set_default(pool_id: int) -> None:
    pool = get_pool(pool_id)
    if pool is None:
        raise PoolError("存储池不存在")
    if not pool.is_active:
        raise PoolError("停用的存储池不能设为默认")
    probe_writable(pool.directory)
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE storage_pools SET is_default = FALSE WHERE is_default = TRUE")
            cur.execute("UPDATE storage_pools SET is_default = TRUE WHERE id = %s", (pool_id,))
    logger.info("默认存储池已切换为 #%s", pool_id)


def delete_pool(pool_id: int) -> None:
    pool = get_pool(pool_id)
    if pool is None:
        raise PoolError("存储池不存在")
    if pool.is_default:
        raise PoolError("默认存储池不能删除，请先把其它池设为默认")
    with db.get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM images WHERE pool_id = %s", (pool_id,))
            if cur.fetchone()["c"]:
                raise PoolError("该存储池中还有镜像，不能删除")
            cur.execute("DELETE FROM storage_pools WHERE id = %s", (pool_id,))
    logger.info("已删除存储池 #%s %s", pool_id, pool.name)


# --------------------------------------------------------------------------
# 启动时确保池目录可用
# --------------------------------------------------------------------------
def ensure_all_dirs() -> None:
    for pool in list_pools(active_only=True):
        try:
            ensure_pool_dir(pool)
        except OSError:
            logger.exception("存储池 #%s 目录不可用：%s", pool.id, pool.path)
