"""上传限制、磁盘保护与越权路径的针对性检查。"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import drop_schema, test_dsn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"
PORT = 8213
BASE = f"http://127.0.0.1:{PORT}"
FAIL: list[str] = []
PASS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'} {name} {'' if ok else detail}")
    (PASS if ok else FAIL).append(name if ok else f"{name} :: {detail}")


def csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return m.group(1) if m else ""


def main() -> int:
    data = Path(tempfile.mkdtemp(prefix="iw-limits-"))
    dsn, schema = test_dsn()
    env = {
        **os.environ,
        "IMAGE_WEB_DATA_DIR": str(data),
        "IMAGE_WEB_DATABASE_URL": dsn,
        "IMAGE_WEB_SECRET_KEY": "limits-test",
        "IMAGE_WEB_ADMIN_PASSWORD": "AdminPass1234",
        "IMAGE_WEB_MAX_UPLOAD_BYTES": str(5 * 1024 * 1024),
        "IMAGE_WEB_MIN_FREE_BYTES": str(1024**4),
    }
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(120):
            try:
                if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        c = httpx.Client(base_url=BASE, follow_redirects=False, timeout=120)
        h = c.get("/login").text
        c.post("/login", data={"csrf_token": csrf(h), "email": "admin@example.com", "password": "AdminPass1234"})
        h = c.get("/account?force=1").text
        c.post("/account/password", data={
            "csrf_token": csrf(h), "current_password": "AdminPass1234",
            "new_password": "AdminPass5678", "new_password_confirm": "AdminPass5678",
        })

        print("\n[磁盘余量保护]")
        tok = csrf(c.get("/images/upload").text)
        r = c.post("/images/upload", data={"csrf_token": tok},
                   files={"file": ("ok.img", b"x" * 1024, "application/octet-stream")})
        check("剩余空间不足时拒绝上传", r.status_code == 303 and r.headers["location"] == "/images/upload",
              str(r.status_code))
        check("给出空间不足提示", "存储空间不足" in c.get("/images/upload").text)
        leftovers = list((data / "uploads").iterdir())
        check("拒绝后未残留临时文件", leftovers == [], str(leftovers))

        print("\n[上传大小限制]")
        env_proc = subprocess.Popen(
            [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8214", "--log-level", "warning"],
            cwd=str(ROOT),
            env={**os.environ, "IMAGE_WEB_DATA_DIR": str(data), "IMAGE_WEB_DATABASE_URL": dsn,
                 "IMAGE_WEB_SECRET_KEY": "limits-test",
                 "IMAGE_WEB_MAX_UPLOAD_BYTES": str(5 * 1024 * 1024), "IMAGE_WEB_MIN_FREE_BYTES": "0"},
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
        )
        try:
            base2 = "http://127.0.0.1:8214"
            for _ in range(120):
                try:
                    if httpx.get(f"{base2}/healthz", timeout=1).status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.25)
            c2 = httpx.Client(base_url=base2, follow_redirects=False, timeout=120)
            hh = c2.get("/login").text
            c2.post("/login", data={"csrf_token": csrf(hh), "email": "admin@example.com", "password": "AdminPass5678"})
            tok = csrf(c2.get("/images/upload").text)

            json_headers = {"Accept": "application/json"}
            r = c2.post("/images/upload", data={"csrf_token": tok}, headers=json_headers,
                        files={"file": ("small.img", b"y" * (3 * 1024 * 1024), "application/octet-stream")})
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            check("5MB 上限下 3MB 可上传", r.status_code == 200 and body.get("ok") is True,
                  f"{r.status_code} {r.text[:120]}")
            check("成功响应带跳转地址", body.get("redirect", "").startswith("/images/"), str(body))

            r = c2.post("/images/upload", data={"csrf_token": tok}, headers=json_headers,
                        files={"file": ("big.img", b"z" * (9 * 1024 * 1024), "application/octet-stream")})
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            check("超限文件返回 413", r.status_code == 413, str(r.status_code))
            check("超限响应含错误信息", "超过大小限制" in body.get("error", ""), str(body))
            remain = [p.name for p in (data / "uploads").iterdir() if p.name.endswith(".part")]
            check("超限后无临时片段残留", remain == [], str(remain))
            stored = list((data / "uploads").iterdir())
            check("仅保存了合法文件", len(stored) == 1, str(stored))

            print("\n[表单回退路径]")
            r = c2.post("/images/upload", data={"csrf_token": tok},
                        files={"file": ("big2.img", b"z" * (9 * 1024 * 1024), "application/octet-stream")})
            check("无 JS 时超限走重定向", r.status_code == 303 and r.headers["location"] == "/images/upload",
                  f"{r.status_code} {r.headers.get('location')}")
            check("重定向响应未写入文件", len(list((data / "uploads").iterdir())) == 1,
                  str([p.name for p in (data / "uploads").iterdir()]))

            print("\n[内容类型与边界]")
            r = c2.post("/images/upload", data={"csrf_token": tok})
            check("缺少文件时拒绝", r.status_code == 303)
            r = c2.post("/images/upload", content=b"plain", headers={"content-type": "text/plain"})
            check("非 multipart 被拒绝", r.status_code == 303)
            r = c2.get("/images/999999")
            check("不存在的镜像 404", r.status_code == 404, str(r.status_code))
            r = c2.get("/images/abc")
            check("非法 ID 返回 400/422", r.status_code in (400, 422), str(r.status_code))
            r = c2.get("/images/999999/download")
            check("下载不存在记录 404", r.status_code == 404, str(r.status_code))
        finally:
            env_proc.terminate()
            env_proc.wait(timeout=10)
        return 0 if not FAIL else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(data, ignore_errors=True)
        drop_schema(schema)


if __name__ == "__main__":
    code = main()
    print(f"\n结果：{len(PASS)} 通过，{len(FAIL)} 失败")
    for f in FAIL:
        print("  -", f)
    sys.exit(code)
