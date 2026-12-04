"""断点续传的分块存储。

一次上传会话在 ``CHUNK_DIR/<session_id>/`` 下保存分片 ``000000.part`` 等，
全部到齐后按序拼接为最终文件并计算 MD5/SHA-256。

设计要点：
- 分片写入使用 ``.tmp`` 后缀 + ``os.replace``，避免半截分片被误认为完整。
- 每个分片记录长度，服务端据此推导已上传区间，客户端断线重连后可跳过。
- 拼接完成前不产生 ``images`` 记录，失败不会留下脏数据。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

COPY_CHUNK = 4 * 1024 * 1024


class ChunkError(Exception):
    pass


class ChunkMismatch(ChunkError):
    """分片序号或大小不合法。"""


@dataclass
class ChunkState:
    session_id: str
    received: list[int]
    uploaded_bytes: int
    total_chunks: int


def _root() -> Path:
    from . import config

    return config.CHUNK_DIR


def ensure_session_dir(session_id: str) -> Path:
    if not _valid_id(session_id):
        raise ChunkError("非法的上传会话")
    path = _root() / session_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _valid_id(session_id: str) -> bool:
    if not session_id or len(session_id) > 64:
        return False
    return all(ch.isalnum() or ch in "-_" for ch in session_id)


def chunk_path(session_id: str, index: int) -> Path:
    return ensure_session_dir(session_id) / f"{index:06d}.part"


def received_indexes(session_id: str, total_chunks: int) -> ChunkState:
    directory = ensure_session_dir(session_id)
    received: list[int] = []
    uploaded = 0
    for entry in directory.glob("*.part"):
        stem = entry.stem
        if not stem.isdigit():
            continue
        index = int(stem)
        if index >= total_chunks:
            continue
        received.append(index)
        try:
            uploaded += entry.stat().st_size
        except FileNotFoundError:
            continue
    return ChunkState(
        session_id=session_id,
        received=sorted(received),
        uploaded_bytes=uploaded,
        total_chunks=total_chunks,
    )


def write_chunk(session_id: str, index: int, data: bytes) -> int:
    """原子写入一个分片，返回写入字节数。"""
    target = chunk_path(session_id, index)
    temp = target.with_suffix(".part.tmp")
    with open(temp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(temp, target)
    return len(data)


def remove_chunk(session_id: str, index: int) -> None:
    try:
        chunk_path(session_id, index).unlink()
    except FileNotFoundError:
        pass


def merge_chunks(session_id: str, total_chunks: int, dest: Path) -> tuple[int, str, str]:
    """按序拼接所有分片到 dest，返回 (字节数, md5, sha256)。

    拼接过程边读边算哈希，不占额外内存。缺失分片会抛 ChunkMismatch。
    """
    directory = ensure_session_dir(session_id)
    tmp_dest = dest.with_name(dest.name + ".merge.tmp")
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()
    size = 0
    try:
        with open(tmp_dest, "wb") as out:
            for index in range(total_chunks):
                part = directory / f"{index:06d}.part"
                if not part.is_file():
                    raise ChunkMismatch(f"缺少分片 {index}")
                with open(part, "rb") as fh:
                    while True:
                        block = fh.read(COPY_CHUNK)
                        if not block:
                            break
                        md5.update(block)
                        sha256.update(block)
                        size += len(block)
                        out.write(block)
            out.flush()
            os.fsync(out.fileno())
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp_dest, dest)
    except BaseException:
        try:
            tmp_dest.unlink()
        except FileNotFoundError:
            pass
        raise
    return size, md5.hexdigest(), sha256.hexdigest()


def cleanup_session(session_id: str) -> None:
    if not _valid_id(session_id):
        return
    shutil.rmtree(_root() / session_id, ignore_errors=True)


def new_session_id() -> str:
    return uuid.uuid4().hex
