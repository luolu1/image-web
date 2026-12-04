"""流式 multipart 解析：文件直接落盘，不经过内存缓冲。"""
from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from python_multipart.multipart import MultipartParser, parse_options_header

CHUNK_SIZE = 1024 * 1024
MAX_FIELD_BYTES = 64 * 1024
MAX_FIELDS = 32
MAX_HEADER_BYTES = 16 * 1024


class MultipartError(Exception):
    pass


class UploadTooLarge(MultipartError):
    def __init__(self, max_bytes: int) -> None:
        super().__init__("上传内容超过大小限制")
        self.max_bytes = max_bytes


@dataclass
class ParsedUpload:
    fields: dict[str, str] = field(default_factory=dict)
    original_filename: str = ""
    stored_filename: str = ""
    size_bytes: int = 0
    md5: str = ""
    sha256: str = ""
    temp_path: Path | None = None


def _safe_suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    if not suffix or len(suffix) > 12 or not suffix[1:].isalnum():
        return ""
    return suffix


def sanitize_filename(name: str | None) -> str:
    raw = (name or "").replace("\\", "/").split("/")[-1]
    cleaned = "".join(ch for ch in raw if ch.isprintable() and ch not in "\r\n\t")
    cleaned = cleaned.strip().strip(".")
    if not cleaned:
        cleaned = "image"
    return cleaned[:200]


class _Collector:
    def __init__(self, dest_dir: Path, max_bytes: int) -> None:
        self.dest_dir = dest_dir
        self.max_bytes = max_bytes
        self.result = ParsedUpload()
        self._name_parts: list[bytes] = []
        self._value_parts: list[bytes] = []
        self._headers_done = False
        self._field_name: str | None = None
        self._filename: str | None = None
        self._fh: BinaryIO | None = None
        self._md5 = hashlib.md5()
        self._sha256 = hashlib.sha256()
        self._size = 0
        self._field_bytes = 0
        self._file_count = 0

    # --- part lifecycle -------------------------------------------------
    def on_part_begin(self) -> None:
        self._name_parts = []
        self._value_parts = []
        self._headers_done = False
        self._field_name = None
        self._filename = None
        self._field_bytes = 0

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._name_parts.append(bytes(data[start:end]))

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._value_parts.append(bytes(data[start:end]))

    def on_header_end(self) -> None:
        name = b"".join(self._name_parts).strip().lower()
        value = b"".join(self._value_parts).strip()
        self._name_parts = []
        self._value_parts = []
        if name == b"content-disposition":
            _, params = parse_options_header(value)
            raw_name = params.get(b"name")
            if raw_name is not None:
                self._field_name = raw_name.decode("utf-8", "replace")
            raw_filename = params.get(b"filename")
            if raw_filename is not None:
                self._filename = raw_filename.decode("utf-8", "replace")

    def on_headers_finished(self) -> None:
        self._headers_done = True
        if self._field_name is None:
            return
        if self._filename is not None:
            if self._file_count > 0:
                raise MultipartError("一次只能上传一个镜像文件")
            self._file_count += 1
            self.result.original_filename = sanitize_filename(self._filename)
            suffix = _safe_suffix(self.result.original_filename)
            stored = f"{uuid.uuid4().hex}{suffix}"
            self.result.stored_filename = stored
            if self.result.temp_path is not None:  # pragma: no cover - 防御
                raise MultipartError("内部错误：重复的文件部件")
            self.result.temp_path = self.dest_dir / f".upload-{uuid.uuid4().hex}.part"
            self._fh = open(self.result.temp_path, "wb")
        else:
            if len(self.result.fields) >= MAX_FIELDS:
                raise MultipartError("表单字段过多")

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if not self._headers_done or self._field_name is None:
            return
        chunk = data[start:end]
        if not chunk:
            return
        if self._fh is not None:
            self._size += len(chunk)
            if self._size > self.max_bytes:
                raise UploadTooLarge(self.max_bytes)
            self._md5.update(chunk)
            self._sha256.update(chunk)
            self._fh.write(chunk)
        else:
            self._field_bytes += len(chunk)
            if self._field_bytes > MAX_FIELD_BYTES:
                raise MultipartError(f"字段 {self._field_name} 内容过长")
            self._value_parts.append(chunk)

    def on_part_end(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None
            self.result.size_bytes = self._size
            self.result.md5 = self._md5.hexdigest()
            self.result.sha256 = self._sha256.hexdigest()
        elif self._field_name is not None:
            raw = b"".join(self._value_parts)
            self.result.fields[self._field_name] = raw.decode("utf-8", "replace")
        self._value_parts = []
        self._field_name = None

    def abort(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
        if self.result.temp_path is not None:
            try:
                self.result.temp_path.unlink()
            except FileNotFoundError:
                pass


async def parse_upload(
    stream,
    content_type: str,
    dest_dir: Path,
    max_bytes: int,
) -> ParsedUpload:
    if not content_type.lower().startswith("multipart/form-data"):
        raise MultipartError("请求格式必须为 multipart/form-data")
    boundary = None
    for part in content_type.split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.strip().lower() == "boundary":
            boundary = value.strip().strip('"')
            break
    if not boundary:
        raise MultipartError("缺少 multipart boundary")

    dest_dir.mkdir(parents=True, exist_ok=True)
    collector = _Collector(dest_dir, max_bytes)
    parser = MultipartParser(
        boundary.encode("utf-8"),
        callbacks={
            "on_part_begin": collector.on_part_begin,
            "on_header_field": collector.on_header_field,
            "on_header_value": collector.on_header_value,
            "on_header_end": collector.on_header_end,
            "on_headers_finished": collector.on_headers_finished,
            "on_part_data": collector.on_part_data,
            "on_part_end": collector.on_part_end,
        },
    )
    try:
        async for chunk in stream:
            parser.write(chunk)
        parser.finalize()
    except BaseException:
        collector.abort()
        raise

    if not collector.result.stored_filename:
        collector.abort()
        raise MultipartError("未找到镜像文件")
    if collector.result.size_bytes == 0:
        collector.abort()
        raise MultipartError("镜像文件为空")
    return collector.result


def commit_upload(upload: ParsedUpload, dest_dir: Path) -> Path:
    """把临时文件移动到最终位置，返回最终路径。"""
    if upload.temp_path is None or not upload.stored_filename:
        raise MultipartError("上传数据不完整")
    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / upload.stored_filename
    try:
        os.replace(upload.temp_path, final_path)
    except OSError:
        shutil.move(str(upload.temp_path), str(final_path))
    upload.temp_path = None
    return final_path


def discard_upload(upload: ParsedUpload, dest_dir: Path) -> None:
    if upload.temp_path is not None:
        try:
            upload.temp_path.unlink()
        except FileNotFoundError:
            pass
        upload.temp_path = None
    if upload.stored_filename:
        target = dest_dir / upload.stored_filename
        if target.parent == dest_dir:
            try:
                target.unlink()
            except FileNotFoundError:
                pass
