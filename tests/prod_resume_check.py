"""针对生产 systemd 实例（8000）的真实断点续传验收。

创建临时用户 -> 传第 1 块 -> 模拟中断 -> 观察已收分块 -> 重新 init 复用会话
-> 续传剩余分块 -> 合并 -> 从数据库与下载内容双重校验 MD5 -> 清理。
"""
from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.security import hash_password  # noqa: E402

BASE = "http://127.0.0.1:8000"
DSN = "postgresql://imageweb:imageweb_dev_pw@127.0.0.1:5432/imageweb"
EMAIL = "resume-prod@test.local"
PW = "ResumeProd123!"
FILENAME = "prod-resume-probe.bin"

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name if ok else f"{name} :: {detail}")
    print(f"  {'PASS' if ok else 'FAIL'} {name} {'' if ok else detail}")


def csrf(html: str) -> str:
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return m.group(1) if m else ""


def cleanup() -> None:
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT stored_filename FROM images WHERE original_filename = %s", (FILENAME,))
            for (stored,) in cur.fetchall():
                (ROOT / "data" / "uploads" / stored).unlink(missing_ok=True)
            cur.execute("DELETE FROM images WHERE original_filename = %s", (FILENAME,))
            cur.execute("DELETE FROM upload_sessions WHERE original_filename = %s", (FILENAME,))
            cur.execute("DELETE FROM users WHERE lower(email) = lower(%s)", (EMAIL,))


cleanup()
with psycopg.connect(DSN) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (email, name, password_hash, role, must_change_password)"
            " VALUES (%s, %s, %s, 'user', FALSE)",
            (EMAIL, "Prod Resume Probe", hash_password(PW)),
        )

# 20 MiB => 生产 CHUNK_SIZE 8 MiB 时共 3 块
payload = bytes(range(256)) * (20 * 1024 * 4)  # 20 MiB
total = len(payload)
expected_md5 = hashlib.md5(payload).hexdigest()

with httpx.Client(base_url=BASE, follow_redirects=False, timeout=120) as c:
    page = c.get("/login")
    r = c.post("/login", data={"csrf_token": csrf(page.text), "email": EMAIL, "password": PW})
    check("登录成功", r.status_code == 303, f"status={r.status_code}")

    m = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/upload").text)
    header = {"X-CSRF-Token": m.group(1) if m else ""}
    check("取得 CSRF", bool(header["X-CSRF-Token"]))

    r = c.post("/api/uploads/init", json={"filename": FILENAME, "size": total}, headers=header)
    check("init 返回 200", r.status_code == 200, r.text[:200])
    d = r.json()
    sid, chunk_size, n = d["session_id"], d["chunk_size"], d["total_chunks"]
    check("分块数 > 1（可验证中断）", n >= 3, f"total_chunks={n}, chunk_size={chunk_size}")
    check("初始已收分块为空", d["received"] == [], str(d["received"]))

    # 第 1 块后中断
    body0 = payload[:chunk_size]
    r = c.put(f"/api/uploads/{sid}/chunk/0", content=body0, headers=header)
    check("分块 0 上传成功", r.status_code == 200, r.text[:160])

    st = c.get(f"/api/uploads/{sid}").json()
    check("中断后已收分块 = [0]", st["received"] == [0], str(st["received"]))
    check("中断后已传字节 = 8MiB", st["uploaded_bytes"] == chunk_size, str(st["uploaded_bytes"]))
    check("会话状态仍为 uploading", st["status"] == "uploading", st["status"])

    # 关键：重新 init 必须复用同一会话并回报已收分块
    d2 = c.post("/api/uploads/init", json={"filename": FILENAME, "size": total}, headers=header).json()
    check("重新 init 复用同一会话", d2["session_id"] == sid, f"{d2['session_id']} != {sid}")
    check("重新 init 回报已收分块 [0]", d2["received"] == [0], str(d2["received"]))
    check("重新 init 保留原分块大小", d2["chunk_size"] == chunk_size, str(d2["chunk_size"]))

    # 续传剩余分块
    for i in range(1, n):
        chunk = payload[i * chunk_size:(i + 1) * chunk_size]
        r = c.put(f"/api/uploads/{sid}/chunk/{i}", content=chunk, headers=header)
        if r.status_code != 200:
            check(f"续传分块 {i}", False, r.text[:160])
            break
    else:
        check(f"续传剩余 {n - 1} 个分块", True)

    # 幂等：重复传同一分块应被接受且不重复计数
    r = c.put(f"/api/uploads/{sid}/chunk/0", content=body0, headers=header)
    check("重复上传同一分块被接受", r.status_code == 200, r.text[:160])
    check("重复上传后计数仍为 3 块", len(r.json()["received"]) == n, str(r.json()["received"]))

    r = c.post(f"/api/uploads/{sid}/complete", headers=header)
    check("complete 返回 200", r.status_code == 200, r.text[:300])
    done = r.json()
    image_url = done.get("redirect", "")
    check("complete 返回详情页地址", bool(image_url), str(done))

    detail = c.get(image_url)
    check("详情页可访问", detail.status_code == 200, str(detail.status_code))

    # 数据库校验
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT md5, sha256, size_bytes FROM images WHERE original_filename = %s", (FILENAME,)
            )
            rows = cur.fetchall()
    check("数据库恰好一条记录", len(rows) == 1, str(rows))
    if rows:
        db_md5, db_sha, db_size = rows[0]
        check("数据库 MD5 与源文件一致", db_md5 == expected_md5, f"{db_md5} != {expected_md5}")
        check("数据库大小与源文件一致", int(db_size) == total, f"{db_size} != {total}")

    # 下载内容校验（真实字节完整性）
    dl = c.get(f"/images/{image_url.rsplit('/', 1)[-1]}/download")
    check("下载返回 200", dl.status_code == 200, str(dl.status_code))
    got_md5 = hashlib.md5(dl.content).hexdigest()
    check("下载内容 MD5 一致", got_md5 == expected_md5, f"{got_md5} != {expected_md5}")
    check("下载内容大小一致", len(dl.content) == total, f"{len(dl.content)} != {total}")

cleanup()
with psycopg.connect(DSN) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM upload_sessions WHERE original_filename = %s", (FILENAME,))
        left = cur.fetchone()[0]
check("清理临时数据", left == 0, f"残留 {left}")

print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
for f in FAIL:
    print("  FAIL:", f)
sys.exit(1 if FAIL else 0)
