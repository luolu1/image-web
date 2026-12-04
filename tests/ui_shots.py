"""界面截图：逐页导出 PNG 供人工核对布局。自带隔离实例，不依赖外部服务。"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import drop_schema, test_dsn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"
PORT = 8231
BASE = f"http://127.0.0.1:{PORT}"
OUT = Path("/tmp/shots")
CHROME = "/root/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome"
ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "AdminPass1234"
NEW_PASSWORD = "AdminPass5678"


def shoot() -> None:
    payload = Path("/tmp/demo.iso")
    blob = b"demo operating system image " * 20000
    payload.write_bytes(blob)
    md5 = hashlib.md5(blob).hexdigest()

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME)
        page = browser.new_page(viewport={"width": 1400, "height": 950})
        page.goto(f"{BASE}/login")
        page.screenshot(path=str(OUT / "01-login.png"), full_page=True)

        page.fill('input[name="email"]', ADMIN_EMAIL)
        page.fill('input[name="password"]', ADMIN_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_url("**/account?force=1")
        page.screenshot(path=str(OUT / "02-account-force.png"), full_page=True)
        form = page.locator('form[action="/account/password"]')
        form.locator('input[name="current_password"]').fill(ADMIN_PASSWORD)
        form.locator('input[name="new_password"]').fill(NEW_PASSWORD)
        form.locator('input[name="new_password_confirm"]').fill(NEW_PASSWORD)
        form.locator('button[type="submit"]').click()
        page.wait_for_url("**/overview")
        page.screenshot(path=str(OUT / "03-overview.png"), full_page=True)

        page.goto(f"{BASE}/images/upload")
        page.set_input_files("#file-input", str(payload))
        page.fill('input[name="os_name"]', "Ubuntu")
        page.fill('input[name="os_version"]', "24.04 LTS")
        page.fill('input[name="architecture"]', "x86_64")
        page.fill('textarea[name="description"]', "Server 版安装镜像，含 cloud-init。")
        page.screenshot(path=str(OUT / "04-upload.png"), full_page=True)
        page.click("#submit-btn")
        page.wait_for_url("**/images/*", timeout=60000)
        page.wait_for_load_state("networkidle")
        page.screenshot(path=str(OUT / "05-detail.png"), full_page=True)
        assert md5 in page.content(), "MD5 未显示"
        detail_url = page.url

        page.goto(f"{BASE}/images")
        page.screenshot(path=str(OUT / "06-images-list.png"), full_page=True)

        page.goto(f"{BASE}/admin")
        page.screenshot(path=str(OUT / "07-admin-dashboard.png"), full_page=True)
        page.goto(f"{BASE}/admin/users")
        page.screenshot(path=str(OUT / "08-admin-users.png"), full_page=True)
        page.goto(f"{BASE}/admin/users/new")
        page.screenshot(path=str(OUT / "09-admin-user-new.png"), full_page=True)
        page.goto(f"{BASE}/admin/images")
        page.screenshot(path=str(OUT / "10-admin-images.png"), full_page=True)
        page.goto(f"{BASE}/admin/storage")
        page.screenshot(path=str(OUT / "11-admin-storage.png"), full_page=True)
        page.goto(f"{BASE}/account")
        page.screenshot(path=str(OUT / "12-account.png"), full_page=True)

        page.set_viewport_size({"width": 430, "height": 900})
        page.goto(f"{BASE}/images")
        page.screenshot(path=str(OUT / "13-mobile-list.png"), full_page=True)
        page.goto(f"{BASE}/admin")
        page.screenshot(path=str(OUT / "14-mobile-dashboard.png"), full_page=True)
        page.goto(f"{BASE}/admin/storage")
        page.screenshot(path=str(OUT / "15-mobile-storage.png"), full_page=True)

        anon = browser.new_context(viewport={"width": 430, "height": 900}).new_page()
        anon.goto(f"{BASE}/login")
        assert anon.url.endswith("/login"), f"匿名上下文仍在会话中：{anon.url}"
        anon.screenshot(path=str(OUT / "16-mobile-login.png"), full_page=True)

        print("detail:", detail_url)
        print("md5 ok:", md5)
        print("shots:", len(list(OUT.glob("*.png"))))
        browser.close()


def main() -> int:
    OUT.mkdir(exist_ok=True)
    data = Path(tempfile.mkdtemp(prefix="iw-shots-"))
    dsn, schema = test_dsn()
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT),
        env={**os.environ, "IMAGE_WEB_DATA_DIR": str(data), "IMAGE_WEB_DATABASE_URL": dsn,
             "IMAGE_WEB_SECRET_KEY": "shots",
             "IMAGE_WEB_ADMIN_PASSWORD": ADMIN_PASSWORD, "IMAGE_WEB_MIN_FREE_BYTES": "0"},
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )
    try:
        import httpx

        for _ in range(120):
            try:
                if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        shoot()
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(data, ignore_errors=True)
        drop_schema(schema)


if __name__ == "__main__":
    sys.exit(main())
