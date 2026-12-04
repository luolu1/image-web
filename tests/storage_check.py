"""存储池与仪表盘图表测试：池 CRUD、按池上传/下载/删除、图表渲染。

用法：.venv/bin/python tests/storage_check.py
"""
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
PORT = 8240
BASE = f"http://127.0.0.1:{PORT}"
ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "AdminPass123!"
NEW_PASSWORD = "AdminNewPass123!"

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


def main() -> int:
    data_dir = Path(tempfile.mkdtemp(prefix="iw-storage-"))
    pool_dir = Path(tempfile.mkdtemp(prefix="iw-pool-"))
    dsn, schema = test_dsn()
    env = {
        **os.environ,
        "IMAGE_WEB_DATA_DIR": str(data_dir),
        "IMAGE_WEB_DATABASE_URL": dsn,
        "IMAGE_WEB_SECRET_KEY": "storage-secret",
        "IMAGE_WEB_ADMIN_EMAIL": ADMIN_EMAIL,
        "IMAGE_WEB_ADMIN_PASSWORD": ADMIN_PASSWORD,
        "IMAGE_WEB_MIN_FREE_BYTES": "0",
    }
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(160):
            try:
                if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)

        client = httpx.Client(base_url=BASE, follow_redirects=True, timeout=60)
        r = client.get("/login")
        client.post("/login", data={"csrf_token": csrf(r.text), "email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
        r = client.get("/account?force=1")
        client.post("/account/password", data={
            "csrf_token": csrf(r.text), "current_password": ADMIN_PASSWORD,
            "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD,
        })

        print("\n[存储池设置]")
        r = client.get("/admin/storage")
        check("存储池页面可访问", r.status_code == 200, str(r.status_code))
        check("显示默认存储池", "默认存储池" in r.text)
        check("显示镜像存放路径", str(data_dir / "uploads") in r.text)
        check("含新增表单", 'action="/admin/storage/pools"' in r.text)
        default_row = re.search(r'data-pool-id="(\d+)"\s+data-default="1"', r.text)
        check("标记默认存储池", default_row is not None, "no default marker")
        default_pool_id = default_row.group(1) if default_row else "1"

        print("\n[新增与校验]")
        r = client.post("/admin/storage/pools", data={
            "csrf_token": csrf(r.text), "name": "高速盘", "path": str(pool_dir),
        })
        check("新增存储池成功", "高速盘" in r.text, str(r.status_code))
        check("自动创建池目录", pool_dir.exists())
        check("新池出现在列表中", str(pool_dir) in r.text)
        check("含设为默认操作", re.search(r"/admin/storage/pools/\d+/default", r.text) is not None)

        r = client.post("/admin/storage/pools", data={
            "csrf_token": csrf(r.text), "name": "坏池", "path": "relative/path",
        })
        check("拒绝相对路径", "绝对路径" in r.text)
        r = client.post("/admin/storage/pools", data={
            "csrf_token": csrf(r.text), "name": "高速盘", "path": str(Path(tempfile.mkdtemp()))},
        )
        check("拒绝重名", "同名" in r.text)
        r = client.post("/admin/storage/pools", data={
            "csrf_token": csrf(r.text), "name": "重路径", "path": str(pool_dir)},
        )
        check("拒绝重复路径", "已被其他存储池使用" in r.text)
        r = client.post("/admin/storage/pools", data={
            "csrf_token": csrf(r.text), "name": "根目录", "path": "/"},
        )
        check("拒绝根目录", "根目录" in r.text)

        print("\n[路径不可修改]")
        page = client.get("/admin/storage").text
        edit_forms = re.findall(
            r'<form method="post" action="/admin/storage/pools/\d+"(.*?)</form>', page, re.S
        )
        check("存在修改表单", len(edit_forms) >= 1, f"matched={len(edit_forms)}")
        check("修改表单不含路径输入框", all('name="path"' not in f for f in edit_forms))
        check("页面声明路径不可修改", "存储路径创建后不可修改" in page)
        new_pool_id = re.search(r'data-pool-id="(\d+)"\s+data-default="0"', page).group(1)
        r = client.post(f"/admin/storage/pools/{new_pool_id}", data={
            "csrf_token": csrf(page), "name": "高速盘改名", "path": "/tmp/hijacked",
            "is_active": "on",
        })
        check("改名成功", "高速盘改名" in r.text)
        check("提交新路径被忽略", "/tmp/hijacked" not in r.text)
        check("原路径保持不变", str(pool_dir) in r.text)
        check("磁盘目录未被新建", not Path("/tmp/hijacked").exists())

        print("\n[按池上传]")
        pool_id = re.search(r'data-pool-id="(\d+)"\s+data-default="0"', r.text).group(1)
        tok = csrf(client.get("/images/upload").text)
        r = client.get("/images/upload")
        check("上传页含存储池下拉", 'name="pool_id"' in r.text and "高速盘" in r.text)
        blob = b"pool scoped image payload " * 4000
        r = client.post("/images/upload", data={
            "csrf_token": tok, "os_name": "Alpine", "os_version": "3.20",
            "architecture": "x86_64", "pool_id": pool_id,
        }, files={"file": ("pool-test.iso", blob, "application/octet-stream")})
        check("上传成功", r.status_code == 200 and "/images/" in str(r.url), str(r.url))
        stored = list(pool_dir.glob("*.iso"))
        check("文件落在所选池目录", len(stored) == 1, str(list(pool_dir.iterdir())))
        check("未写入默认目录", not list((data_dir / "uploads").glob("*.iso")))

        image_id = re.search(r"/images/(\d+)", str(r.url)).group(1)
        r = client.get(f"/images/{image_id}")
        check("详情页显示存储池名", "高速盘" in r.text)
        check("详情页显示存储路径", str(pool_dir) in r.text)
        r = client.get(f"/images/{image_id}/download")
        check("从所选池下载内容一致", r.status_code == 200 and r.content == blob, str(r.status_code))
        r = client.get("/images")
        check("镜像列表显示存储池列", "高速盘" in r.text)

        print("\n[池保护]")
        r = client.post(f"/admin/storage/pools/{pool_id}/delete", data={
            "csrf_token": csrf(client.get("/admin/storage").text),
        })
        check("非空池不可删除", "还有镜像" in r.text)
        r = client.post(f"/admin/storage/pools/{default_pool_id}/delete", data={
            "csrf_token": csrf(client.get("/admin/storage").text),
        })
        check("默认池不可删除", "默认存储池不能删除" in r.text)

        print("\n[仪表盘]")
        r = client.get("/admin")
        check("仪表盘可访问", r.status_code == 200, str(r.status_code))
        for text in ("镜像上传统计", "镜像下载统计", "操作系统类型", "存储池使用量"):
            check(f"含图表：{text}", text in r.text)
        check("渲染环形图 SVG", "<svg" in r.text and "donut-seg" in r.text, "no svg")
        check("含图例", "donut-legend" in r.text)
        check("含总量卡片", "stat-value" in r.text and "镜像总数" in r.text)
        check("含池用量表", "高速盘" in r.text)
        check("图表按百分比绘制", re.search(r'stroke-dasharray="[\d.]+ [\d.]+"', r.text) is not None)

        print("\n[删除镜像释放池]")
        r = client.post(f"/images/{image_id}/delete", data={
            "csrf_token": csrf(client.get(f"/images/{image_id}").text),
        })
        check("删除镜像成功", r.status_code == 200, str(r.status_code))
        check("池目录文件已移除", not list(pool_dir.glob("*.iso")))
        r = client.post(f"/admin/storage/pools/{pool_id}/delete", data={
            "csrf_token": csrf(client.get("/admin/storage").text),
        })
        check("空池可删除", f'data-pool-id="{pool_id}"' not in r.text)

        return 0 if not FAIL else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(data_dir, ignore_errors=True)
        shutil.rmtree(pool_dir, ignore_errors=True)
        drop_schema(schema)


if __name__ == "__main__":
    code = main()
    print(f"\n结果：{len(PASS)} 通过，{len(FAIL)} 失败")
    for item in FAIL:
        print("  -", item)
    sys.exit(code)
