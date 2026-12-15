"""端到端冒烟测试：登录、上传、MD5、下载、权限、管理员操作。

用法：.venv/bin/python tests/e2e_check.py
要求以独立数据目录运行（脚本自行设置），不会污染生产数据。
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import drop_schema, test_dsn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"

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


def start_server(data_dir: Path, port: int, database_url: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "IMAGE_WEB_DATA_DIR": str(data_dir),
        "IMAGE_WEB_DATABASE_URL": database_url,
        "IMAGE_WEB_SECRET_KEY": "test-secret-key-for-e2e",
        "IMAGE_WEB_ADMIN_EMAIL": "admin@test.local",
        "IMAGE_WEB_ADMIN_PASSWORD": "AdminPass123!",
        "IMAGE_WEB_MAX_UPLOAD_BYTES": str(300 * 1024 * 1024),
        "IMAGE_WEB_ALLOW_REGISTRATION": "true",
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                return proc
        except Exception:
            pass
        if proc.poll() is not None:
            out = proc.stdout.read().decode() if proc.stdout else ""
            raise SystemExit(f"server exited early:\n{out}")
        time.sleep(0.25)
    proc.kill()
    raise SystemExit("server did not become ready")


def main() -> int:
    data_dir = Path(tempfile.mkdtemp(prefix="image-web-e2e-"))
    dsn, schema = test_dsn()
    port = 8123
    proc = start_server(data_dir, port, dsn)
    base = f"http://127.0.0.1:{port}"
    try:
        admin = httpx.Client(base_url=base, follow_redirects=False, timeout=120)
        user = httpx.Client(base_url=base, follow_redirects=False, timeout=120)
        anon = httpx.Client(base_url=base, follow_redirects=False, timeout=30)

        print("\n[匿名访问控制]")
        r = anon.get("/images")
        check("未登录访问镜像库跳转登录", r.status_code == 303 and r.headers["location"] == "/login", str(r.status_code))
        r = anon.get("/images/1/download")
        check("未登录下载跳转登录页", r.status_code == 303 and r.headers["location"] == "/login", str(r.status_code))
        r = anon.get("/admin")
        check("未登录访问后台跳转登录", r.status_code == 303 and r.headers["location"] == "/login", str(r.status_code))
        check("安全响应头存在", r.headers.get("x-content-type-options") == "nosniff")

        print("\n[管理员登录与强制改密]")
        r = admin.get("/login")
        html = r.text
        r = admin.post("/login", data={"csrf_token": csrf(html), "email": "admin@test.local", "password": "wrong"})
        check("错误密码被拒绝", r.status_code == 401, str(r.status_code))
        r = admin.post("/login", data={"csrf_token": csrf(html), "email": "admin@test.local", "password": "AdminPass123!"})
        check("管理员登录成功", r.status_code == 303, str(r.status_code))
        check("首次登录强制改密", r.headers.get("location", "").startswith("/account?force=1"), r.headers.get("location", ""))
        r = admin.get("/images")
        check("改密前被拦截回 /account", r.status_code == 303 and "force=1" in r.headers.get("location", ""), r.headers.get("location", ""))
        r = admin.get("/account?force=1")
        r = admin.post("/account/password", data={
            "csrf_token": csrf(r.text),
            "current_password": "AdminPass123!",
            "new_password": "AdminNewPass123!",
            "new_password_confirm": "AdminNewPass123!",
        })
        check("管理员修改密码成功", r.status_code == 303 and r.headers.get("location") == "/overview", r.headers.get("location", ""))

        print("\n[CSRF 防护]")
        r = admin.post("/account", data={"name": "x", "email": "x@y.z", "csrf_token": "bad"})
        check("错误 CSRF 被拒绝", r.status_code == 400, str(r.status_code))

        print("\n[普通用户注册]")
        r = user.get("/register")
        html = r.text
        payload = {
            "csrf_token": csrf(html),
            "name": "张三",
            "department": "研发部",
            "email": "zhangsan@test.local",
            "password": "UserPass123!",
            "password_confirm": "UserPass123!",
        }
        r = user.post("/register", data=payload)
        check("注册成功并登录", r.status_code == 303, str(r.status_code))
        r = user.get("/images")
        check("普通用户可访问镜像库", r.status_code == 200, str(r.status_code))
        r = user.get("/admin")
        check("普通用户访问后台被拒绝", r.status_code == 403, str(r.status_code))

        print("\n[上传与 MD5]")
        r = user.get("/images/upload")
        html = r.text
        token = csrf(html)
        # 1) 小文件：内容已知，校验 MD5
        content = (b"openEuler-24.03-LTS-x86_64.iso\x00" * 5000)
        expected_md5 = hashlib.md5(content).hexdigest()
        expected_sha256 = hashlib.sha256(content).hexdigest()
        r = user.post(
            "/images/upload",
            data={"csrf_token": token, "os_name": "openEuler", "os_version": "24.03 LTS",
                  "architecture": "x86_64", "description": "测试镜像"},
            files={"file": ("openEuler-24.03-LTS-x86_64.iso", content, "application/octet-stream")},
        )
        check("上传成功重定向到详情页", r.status_code == 303, str(r.status_code))
        detail_url = r.headers.get("location", "")
        check("详情页链接正确", detail_url.startswith("/images/"), detail_url)
        r = user.get(detail_url)
        check("详情页显示 MD5", expected_md5 in r.text, "md5 missing")
        check("详情页显示 SHA-256", expected_sha256 in r.text, "sha256 missing")
        check("详情页显示上传日期", bool(re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", r.text)))
        check("详情页显示文件名", "openEuler-24.03-LTS-x86_64.iso" in r.text)
        image_id = int(detail_url.rsplit("/", 1)[-1])

        size_shown = "228.52 KB" if len(content) >= 1024 * 1024 else f"{len(content)/1024:.2f} KB"
        check("详情页显示镜像大小", size_shown in r.text or f"{len(content)} 字节" in r.text, size_shown)

        print("\n[下载完整性]")
        r = user.get(f"/images/{image_id}/download")
        check("下载状态 200", r.status_code == 200, str(r.status_code))
        check("下载内容一致", r.content == content, f"{len(r.content)} vs {len(content)}")
        check("下载 MD5 一致", hashlib.md5(r.content).hexdigest() == expected_md5)
        check("附件文件名正确", "openEuler-24.03-LTS-x86_64.iso" in r.headers.get("content-disposition", ""), r.headers.get("content-disposition", ""))

        print("\n[大文件流式上传]")
        r = user.get("/images/upload")
        token = csrf(r.text)
        big = os.urandom(0)
        big_path = data_dir / "big.img"
        block = os.urandom(1024 * 1024)
        big_md5 = hashlib.md5()
        with open(big_path, "wb") as fh:
            for _ in range(120):
                fh.write(block)
                big_md5.update(block)
        with open(big_path, "rb") as fh:
            r = user.post(
                "/images/upload",
                data={"csrf_token": token, "os_name": "CentOS", "os_version": "9", "architecture": "aarch64"},
                files={"file": ("centos-9-aarch64.img", fh, "application/octet-stream")},
            )
        check("120MB 上传成功", r.status_code == 303, str(r.status_code))
        big_id = int(r.headers.get("location", "/images/0").rsplit("/", 1)[-1])
        r = user.get(f"/images/{big_id}")
        check("大文件 MD5 正确", big_md5.hexdigest() in r.text, big_md5.hexdigest())
        r = user.get(f"/images/{big_id}/download")
        check("大文件下载大小一致", len(r.content) == 120 * 1024 * 1024, str(len(r.content)))

        print("\n[重复 MD5 提示]")
        r = user.get("/images/upload")
        token = csrf(r.text)
        r = user.post(
            "/images/upload",
            data={"csrf_token": token},
            files={"file": ("copy.iso", content, "application/octet-stream")},
        )
        check("重复文件仍可上传", r.status_code == 303, str(r.status_code))
        r = user.get("/images")
        check("列表出现重复提示", "MD5 相同" in r.text, "no duplicate warning")

        print("\n[权限隔离]")
        admin2 = httpx.Client(base_url=base, follow_redirects=False, timeout=60)
        r = admin2.get("/login")
        r = admin2.post("/login", data={"csrf_token": csrf(r.text), "email": "admin@test.local", "password": "AdminNewPass123!"})
        check("管理员再次登录", r.status_code == 303, str(r.status_code))
        r = admin2.get("/admin")
        check("管理员访问后台", r.status_code == 200, str(r.status_code))
        r = admin2.get(f"/admin/users/{image_id}")
        check("管理员查看用户详情 404（不存在）", r.status_code == 404, str(r.status_code))

        other = httpx.Client(base_url=base, follow_redirects=False, timeout=60)
        r = other.get("/register")
        r = other.post("/register", data={
            "csrf_token": csrf(r.text), "name": "李四", "department": "测试部",
            "email": "lisi@test.local", "password": "OtherPass123!", "password_confirm": "OtherPass123!",
        })
        check("第二个用户注册", r.status_code == 303, str(r.status_code))
        r = other.get("/images/upload")
        r = other.post(
            "/images/upload",
            data={"csrf_token": csrf(r.text), "os_name": "Alpine", "os_version": "3.20",
                  "architecture": "x86_64", "description": "他人镜像"},
            files={"file": ("other.iso", b"other-user-image", "application/octet-stream")},
        )
        check("第二个用户上传自己的镜像", r.status_code == 303, str(r.status_code))
        other_image_id = int(r.headers.get("location", "/images/0").rsplit("/", 1)[-1])
        r = user.get("/images")
        check("普通用户列表包含自己的镜像", "openEuler-24.03-LTS-x86_64.iso" in r.text, "own image missing")
        check("普通用户列表不含他人镜像", "other.iso" not in r.text, "other image leaked")
        check("普通用户筛选项不含他人系统", "Alpine" not in r.text, "other system leaked")
        check("普通用户筛选项不含他人部门", "测试部" not in r.text, "other department leaked")
        r = user.get("/overview")
        check("个人概览不含他人镜像", "other.iso" not in r.text, "other image leaked")
        check("个人概览不含他人姓名", "李四" not in r.text, "other user leaked")
        r = other.get(f"/images/{image_id}")
        check("他人查看镜像详情被拒绝", r.status_code == 404, str(r.status_code))
        r = other.get(f"/images/{image_id}/download")
        check("他人下载被拒绝", r.status_code == 404, str(r.status_code))
        r = other.post(f"/images/{image_id}/delete", data={"csrf_token": csrf(other.get("/images").text)})
        check("他人不能删除镜像", r.status_code == 403, str(r.status_code))
        r = other.get(f"/images/{other_image_id}")
        check("用户可查看自己的详情", r.status_code == 200, str(r.status_code))
        r = other.get(f"/images/{other_image_id}/download")
        check("用户可下载自己的镜像", r.status_code == 200 and r.content == b"other-user-image", str(r.status_code))

        r = other.get("/images/upload")
        r = other.post(
            "/images/upload",
            data={"csrf_token": csrf(r.text)},
            files={"file": ("other-copy.iso", content, "application/octet-stream")},
        )
        check("他人上传同 MD5 文件成功", r.status_code == 303, str(r.status_code))
        r = other.get(r.headers.get("location", "/images"))
        check("重复提示不泄露他人文件名", "openEuler-24.03-LTS-x86_64.iso" not in r.text, "other filename leaked")

        print("\n[管理员治理]")
        r = admin2.get("/admin/images")
        check("后台镜像管理可用", r.status_code == 200 and "openEuler" in r.text and "other.iso" in r.text, str(r.status_code))
        r = admin2.post(f"/images/{image_id}/delete", data={"csrf_token": csrf(r.text)})
        check("管理员删除他人镜像", r.status_code == 303, str(r.status_code))
        r = user.get(f"/images/{image_id}")
        check("删除后详情 404", r.status_code == 404, str(r.status_code))

        r = admin2.get("/admin/users")
        check("用户管理列表含张三", "zhangsan@test.local" in r.text)
        user_row = re.search(r'/admin/users/(\d+)/edit', r.text)
        check("用户编辑链接存在", bool(user_row))

        print("\n[登出]")
        r = user.post("/logout", data={"csrf_token": csrf(user.get("/account").text)})
        check("登出成功", r.status_code == 303, str(r.status_code))
        r = user.get("/images")
        check("登出后需重新登录", r.status_code == 303, str(r.status_code))

        print("\n[服务端内存占用]")
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True).stdout
        pid = None
        for line in out.splitlines():
            if f":{port}" in line:
                m = re.search(r"pid=(\d+)", line)
                if m:
                    pid = m.group(1)
                    break
        if pid:
            rss = Path(f"/proc/{pid}/status").read_text()
            vm = re.search(r"VmRSS:\s+(\d+) kB", rss)
            if vm:
                mb = int(vm.group(1)) / 1024
                check(f"上传 120MB 后常驻内存 < 260MB（实测 {mb:.0f}MB）", mb < 260, f"{mb:.0f}MB")

        return 0 if not FAIL else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        import shutil

        shutil.rmtree(data_dir, ignore_errors=True)
        drop_schema(schema)


if __name__ == "__main__":
    code = main()
    print(f"\n结果：{len(PASS)} 通过，{len(FAIL)} 失败")
    for item in FAIL:
        print(f"  - {item}")
    sys.exit(code)
