"""断点续传专项测试：分块协议、中断恢复、并发、取消与 CSRF。

用法：.venv/bin/python tests/resume_check.py
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import drop_schema, test_dsn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"
PORT = 8241
BASE = f"http://127.0.0.1:{PORT}"

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        PASS.append(name)
        print(f"  \033[32mPASS\033[0m {name}")
    else:
        FAIL.append(f"{name} :: {detail}")
        print(f"  \033[31mFAIL\033[0m {name} {detail}")


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else ""


def start_server(data: Path, dsn: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "IMAGE_WEB_DATA_DIR": str(data),
        "IMAGE_WEB_DATABASE_URL": dsn,
        "IMAGE_WEB_SECRET_KEY": "resume-test-secret",
        "IMAGE_WEB_ADMIN_EMAIL": "admin@test.local",
        "IMAGE_WEB_ADMIN_PASSWORD": "AdminPass123!",
        "IMAGE_WEB_MAX_UPLOAD_BYTES": str(64 * 1024 * 1024),
        "IMAGE_WEB_CHUNK_SIZE": str(1024 * 1024),
        "IMAGE_WEB_MIN_FREE_BYTES": "0",
        "IMAGE_WEB_ALLOW_REGISTRATION": "false",
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    for _ in range(120):
        try:
            if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                return proc
        except Exception:
            pass
        if proc.poll() is not None:
            out = proc.stdout.read().decode() if proc.stdout else ""
            raise SystemExit(f"server exited early:\n{out}")
        time.sleep(0.25)
    proc.kill()
    raise SystemExit("server did not become ready")


def login() -> tuple[httpx.Client, str]:
    client = httpx.Client(base_url=BASE, follow_redirects=False, timeout=60)
    html = client.get("/login").text
    client.post("/login", data={"csrf_token": csrf(html), "email": "admin@test.local",
                                "password": "AdminPass123!"})
    html = client.get("/account?force=1").text
    client.post("/account/password", data={
        "csrf_token": csrf(html),
        "current_password": "AdminPass123!",
        "new_password": "AdminNewPass123!",
        "new_password_confirm": "AdminNewPass123!",
    })
    page = client.get("/images/upload")
    if page.status_code != 200:
        raise SystemExit(
            f"上传页不可用：{page.status_code} -> {page.headers.get('location')}"
        )
    token = csrf(page.text)
    if not token:
        raise SystemExit("上传页缺少 csrf_token")
    return client, token


def main() -> int:
    data = Path(tempfile.mkdtemp(prefix="iw-resume-"))
    dsn, schema = test_dsn()
    proc = start_server(data, dsn)
    try:
        client, token = login()
        headers = {"X-CSRF-Token": token, "Content-Type": "application/octet-stream"}
        blob = os.urandom(5 * 1024 * 1024 + 12345)
        size = len(blob)
        md5 = hashlib.md5(blob).hexdigest()
        chunk = 1024 * 1024
        total = (size + chunk - 1) // chunk

        print("\n[初始化与元数据]")
        json_headers = {"X-CSRF-Token": token}
        r = client.post("/api/uploads/init", json={"filename": "resume-test.iso", "size": size,
                                                   "os_name": "TestOS", "architecture": "x86_64"},
                        headers=json_headers)
        check("init 返回 200", r.status_code == 200, f"{r.status_code} {r.text[:300]}")
        if r.status_code != 200:
            return 1
        info = r.json()
        check("返回 session_id", bool(info.get("session_id")), str(info))
        check("分块大小符合配置", info.get("chunk_size") == chunk, str(info.get("chunk_size")))
        check("总分片数正确", info.get("total_chunks") == total, f'{info.get("total_chunks")} != {total}')
        check("初始已收分片为空", info.get("received") == [], str(info.get("received")))
        sid = info["session_id"]

        print("\n[CSRF 防护]")
        r = client.post("/api/uploads/init", json={"filename": "x.iso", "size": 10},
                        headers={"X-CSRF-Token": "bad"})
        check("缺失/错误 CSRF 返回 400", r.status_code == 400, str(r.status_code))
        r = client.post("/api/uploads/init", json={"filename": "x.iso", "size": 10},
                        headers={"X-CSRF-Token": ""})
        check("空 CSRF 返回 400", r.status_code == 400, str(r.status_code))

        print("\n[分片上传与状态]")
        def put(index: int) -> int:
            part = blob[index * chunk:(index + 1) * chunk]
            resp = client.put(f"/api/uploads/{sid}/chunk/{index}", content=part, headers=headers)
            return resp.status_code

        check("首片上传成功", put(0) == 200)
        check("第二片上传成功", put(1) == 200)
        r = client.get(f"/api/uploads/{sid}")
        state = r.json()
        check("状态查询返回 200", r.status_code == 200, str(r.status_code))
        check("已收分片记录正确", state.get("received") == [0, 1], str(state.get("received")))
        check("已上传字节数正确", state.get("uploaded_bytes") == 2 * chunk, str(state.get("uploaded_bytes")))

        r = client.put(f"/api/uploads/{sid}/chunk/{total}", content=b"x", headers=headers)
        check("越界分片返回 400", r.status_code == 400, str(r.status_code))
        r = client.put(f"/api/uploads/{sid}/chunk/0", content=b"x" * (chunk + 1), headers=headers)
        check("超大分片返回 413", r.status_code == 413, str(r.status_code))
        r = client.put(f"/api/uploads/{sid}/chunk/2", content=b"", headers=headers)
        check("空分片返回 400", r.status_code == 400, str(r.status_code))

        print("\n[未完成时禁止 complete]")
        r = client.post(f"/api/uploads/{sid}/complete", headers={"X-CSRF-Token": token})
        check("缺分片时 complete 返回 400", r.status_code == 400, str(r.status_code))
        check("返回缺失分片列表", isinstance(r.json().get("missing"), list), str(r.json())[:200])

        print("\n[模拟中断后重新 init 复用会话]")
        r = client.post("/api/uploads/init", json={"filename": "resume-test.iso", "size": size}, headers=json_headers)
        again = r.json()
        check("重新 init 复用同一 session_id", again.get("session_id") == sid,
              f'{again.get("session_id")} != {sid}')
        check("复用后已收分片保留", again.get("received") == [0, 1], str(again.get("received")))
        check("复用后元数据已更新", again.get("total_chunks") == total)

        print("\n[并发补齐剩余分片]")
        remaining = [i for i in range(total) if i not in (0, 1)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            codes = list(pool.map(put, remaining))
        check("并发分片全部成功", all(code == 200 for code in codes), str(codes))

        r = client.get(f"/api/uploads/{sid}")
        state = r.json()
        check("全部分片已收齐", state.get("received") == list(range(total)), str(state.get("received"))[:200])
        check("已上传字节数等于文件大小", state.get("uploaded_bytes") == size, str(state.get("uploaded_bytes")))

        print("\n[完成并校验]")
        r = client.post(f"/api/uploads/{sid}/complete", headers={"X-CSRF-Token": token})
        check("complete 返回 200", r.status_code == 200, f"{r.status_code} {r.text[:200]}")
        done = r.json()
        check("返回跳转地址", str(done.get("redirect", "")).startswith("/images/"), str(done))
        image_id = done["redirect"].rsplit("/", 1)[-1]

        r = client.get(f"/images/{image_id}")
        check("详情页显示 MD5", md5 in r.text, "md5 missing")
        check("详情页显示原始文件名", "resume-test.iso" in r.text)
        r = client.get(f"/images/{image_id}/download")
        check("下载内容一致", r.status_code == 200 and hashlib.md5(r.content).hexdigest() == md5,
              f"{r.status_code} {len(r.content)}")

        r = client.post(f"/api/uploads/{sid}/complete", headers={"X-CSRF-Token": token})
        check("重复 complete 幂等返回 200", r.status_code == 200 and r.json().get("ok") is True,
              str(r.status_code))
        check("分片目录已清理", not (data / "chunks" / sid).exists())

        print("\n[取消会话]")
        r = client.post("/api/uploads/init", json={"filename": "cancel-me.iso", "size": 2 * chunk}, headers=json_headers)
        cancel_sid = r.json()["session_id"]
        client.put(f"/api/uploads/{cancel_sid}/chunk/0", content=blob[:chunk], headers=headers)
        check("取消前分片存在", (data / "chunks" / cancel_sid).is_dir())
        r = client.delete(f"/api/uploads/{cancel_sid}", headers={"X-CSRF-Token": token})
        check("取消返回 200", r.status_code == 200, str(r.status_code))
        check("取消后分片目录已删除", not (data / "chunks" / cancel_sid).exists())
        r = client.get(f"/api/uploads/{cancel_sid}")
        check("取消后状态为 cancelled", r.json().get("status") == "cancelled", str(r.json()))
        r = client.put(f"/api/uploads/{cancel_sid}/chunk/0", content=b"x", headers=headers)
        check("取消后上传分片返回 409", r.status_code == 409, str(r.status_code))
        r = client.post("/api/uploads/init", json={"filename": "cancel-me.iso", "size": 2 * chunk}, headers=json_headers)
        check("取消后重新 init 创建新会话", r.json().get("session_id") != cancel_sid)

        print("\n[会话隔离]")
        other = httpx.Client(base_url=BASE, follow_redirects=False, timeout=30)
        r = other.get(f"/api/uploads/{sid}")
        check("未登录访问他人会话被拦截", r.status_code in (303, 401, 403), str(r.status_code))

        print("\n[非法参数]")
        r = client.post("/api/uploads/init", json={"filename": "empty.iso", "size": 0},
                        headers=json_headers)
        check("大小为 0 返回 400", r.status_code == 400, f"{r.status_code} {r.text[:200]}")
        r = client.post("/api/uploads/init", json={"filename": "big.iso", "size": 65 * 1024 * 1024},
                        headers=json_headers)
        check("超过上限返回 413", r.status_code == 413, f"{r.status_code} {r.text[:200]}")
        r = client.post("/api/uploads/init", content=b"not json",
                        headers={"X-CSRF-Token": token, "Content-Type": "application/json"})
        check("非 JSON 请求体返回 400", r.status_code == 400, str(r.status_code))

        return 0 if not FAIL else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        import shutil

        shutil.rmtree(data, ignore_errors=True)
        drop_schema(schema)


if __name__ == "__main__":
    code = main()
    print(f"\n断点续传测试：{len(PASS)} 通过，{len(FAIL)} 失败")
    for item in FAIL:
        print("  -", item)
    sys.exit(code)
