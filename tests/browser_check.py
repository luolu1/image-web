"""浏览器真实路径：上传成功跳转、超限提示、进度条与删除确认。"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _pg import drop_schema, test_dsn  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"
PORT = 8221
BASE = f"http://127.0.0.1:{PORT}"
CHROME = "/root/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome"
MAX_BYTES = 5 * 1024 * 1024

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'} {name} {'' if ok else detail}")
    (PASS if ok else FAIL).append(name if ok else f"{name} :: {detail}")


def main() -> int:
    data = Path(tempfile.mkdtemp(prefix="iw-browser-"))
    dsn, schema = test_dsn()
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT),
        env={**os.environ, "IMAGE_WEB_DATA_DIR": str(data), "IMAGE_WEB_DATABASE_URL": dsn,
             "IMAGE_WEB_SECRET_KEY": "x",
             "IMAGE_WEB_ADMIN_PASSWORD": "AdminPass1234", "IMAGE_WEB_MAX_UPLOAD_BYTES": str(MAX_BYTES),
             "IMAGE_WEB_MIN_FREE_BYTES": "0"},
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
    )
    try:
        for _ in range(120):
            try:
                if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.25)

        good = Path("/tmp/browser-good.iso")
        blob = b"Ubuntu server image payload " * 40000
        good.write_bytes(blob)
        md5 = hashlib.md5(blob).hexdigest()
        over = Path("/tmp/browser-over.iso")
        over.write_bytes(b"z" * (9 * 1024 * 1024))

        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=CHROME)
            page = browser.new_page(viewport={"width": 1400, "height": 950})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            print("\n[登录与强制改密]")
            page.goto(f"{BASE}/login")
            page.fill('input[name="email"]', "admin@example.com")
            page.fill('input[name="password"]', "AdminPass1234")
            page.click('button[type="submit"]')
            page.wait_for_url("**/account?force=1")
            form = page.locator('form[action="/account/password"]')
            form.locator('input[name="current_password"]').fill("AdminPass1234")
            form.locator('input[name="new_password"]').fill("AdminPass5678")
            form.locator('input[name="new_password_confirm"]').fill("AdminPass5678")
            form.locator('button[type="submit"]').click()
            page.wait_for_url("**/overview")
            check("改密后进入概览", page.url.endswith("/overview"), page.url)
            check("站点名称已渲染", "镜像托管平台" in page.title(), page.title())

            print("\n[超限上传]")
            page.goto(f"{BASE}/images/upload")
            page.set_input_files("#file-input", str(over))
            page.click("#submit-btn")
            page.wait_for_selector("#upload-errors .flash-error", timeout=120000)
            check("页面内显示超限错误", "超过大小限制" in page.inner_text("#upload-errors"))
            check("超限后停留在上传页", page.url.endswith("/images/upload"), page.url)
            check("超限后按钮恢复可用", page.is_enabled("#submit-btn"))
            check("超限后未落盘", list((data / "uploads").iterdir()) == [],
                  str([f.name for f in (data / "uploads").iterdir()]))

            print("\n[成功上传]")
            page.goto(f"{BASE}/images/upload")
            page.set_input_files("#file-input", str(good))
            page.fill('input[name="os_name"]', "Ubuntu")
            page.fill('input[name="os_version"]', "24.04 LTS")
            page.fill('input[name="architecture"]', "x86_64")
            page.click("#submit-btn")
            page.wait_for_url("**/images/*", timeout=120000)
            page.wait_for_load_state("networkidle")
            body = page.inner_text("body")
            check("跳转到详情页", "/images/" in page.url, page.url)
            check("详情页 MD5 正确", md5 in body)
            check("详情页文件名正确", "browser-good.iso" in body)
            check("详情页大小正确", "1.07 MB" in body)
            check("详情页显示成功提示", "镜像上传成功" in body)
            check("无前端脚本错误", errors == [], str(errors))
            detail_url = page.url

            print("\n[删除确认]")
            dismissed: list[str] = []
            accept = {"value": False}

            def on_dialog(dialog):
                dismissed.append(dialog.message)
                dialog.accept() if accept["value"] else dialog.dismiss()

            page.on("dialog", on_dialog)
            page.click('form[action$="/delete"] button[type="submit"]')
            page.wait_for_load_state("networkidle")
            check("取消确认时保留镜像", page.url == detail_url, page.url)
            check("确认框已弹出", len(dismissed) == 1, str(dismissed))

            accept["value"] = True
            page.click('form[action$="/delete"] button[type="submit"]')
            page.wait_for_url("**/images", timeout=30000)
            check("确认后删除并回到列表", page.url.endswith("/images"), page.url)
            check("列表已无镜像行",
                  len(page.query_selector_all(".data-table tbody tr:not(:has(.table-empty))")) == 0,
                  str(len(page.query_selector_all(".data-table tbody tr"))))
            check("删除提示带文件名", "已删除镜像 browser-good.iso" in page.inner_text("body"))
            check("删除后文件已移除", list((data / "uploads").iterdir()) == [],
                  str([f.name for f in (data / "uploads").iterdir()]))

            print("\n[下载]")
            page.goto(f"{BASE}/images/upload")
            page.set_input_files("#file-input", str(good))
            page.click("#submit-btn")
            page.wait_for_url("**/images/*", timeout=120000)
            with page.expect_download() as info:
                page.click('a[href$="/download"]')
            download = info.value
            saved = Path("/tmp/browser-download.iso")
            download.save_as(saved)
            check("下载文件名正确", download.suggested_filename == "browser-good.iso",
                  download.suggested_filename)
            check("下载内容一致", hashlib.md5(saved.read_bytes()).hexdigest() == md5)

            browser.close()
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
    print(f"\n浏览器测试：{len(PASS)} 通过，{len(FAIL)} 失败")
    for item in FAIL:
        print("  -", item)
    sys.exit(code)
