"""布局结构断言（不需要读图）：检查溢出、遮挡、可见性与表单可交互性。"""
from __future__ import annotations

import hashlib
import os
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
PORT = 8230
BASE = f"http://127.0.0.1:{PORT}"
ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "AdminPass1234"
NEW_PASSWORD = "AdminPass5678"
CHROME = "/root/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome"

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'} {name} {detail if not ok else ''}")
    if not ok:
        FAILURES.append(f"{name} :: {detail}")


OVERFLOW_JS = """
() => {
  const docW = document.documentElement.clientWidth;
  const bad = [];
  document.querySelectorAll('body *').forEach(el => {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return;
    if (r.right > docW + 1.5) {
      bad.push(el.tagName.toLowerCase() + '.' + (el.className || '') + ' right=' + Math.round(r.right));
    }
  });
  return {docW, scrollW: document.documentElement.scrollWidth, bad: bad.slice(0, 5)};
}
"""


def audit(page, label: str, *, mobile: bool = False, expect_nav: bool = True) -> None:
    result = page.evaluate(OVERFLOW_JS)
    check(f"{label}: 无横向溢出", result["scrollW"] <= result["docW"] + 1,
          f"scrollW={result['scrollW']} docW={result['docW']} {result['bad']}")
    bump = page.evaluate("""() => {
      const s = getComputedStyle(document.body);
      return {bg: s.backgroundColor, color: s.color, font: s.fontFamily.split(',')[0]};
    }""")
    check(f"{label}: 深色主题已生效", bump["bg"] in ("rgb(14, 17, 22)",), bump["bg"])
    nav = page.query_selector(".topbar")
    if expect_nav:
        check(f"{label}: 顶栏可见", nav is not None and nav.is_visible())
    else:
        check(f"{label}: 未登录页不显示顶栏", nav is None, "topbar unexpectedly present")
    footer = page.query_selector(".footer")
    check(f"{label}: 页脚可见", footer is not None and footer.is_visible())
    if mobile and expect_nav:
        btn = page.query_selector(".mainnav a")
        check(f"{label}: 移动端导航可点击", btn is not None and btn.is_visible())


def main() -> int:
    data = Path(tempfile.mkdtemp(prefix="iw-layout-"))
    dsn, schema = test_dsn()
    proc = subprocess.Popen(
        [str(PY), "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "warning"],
        cwd=str(ROOT),
        env={**os.environ, "IMAGE_WEB_DATA_DIR": str(data), "IMAGE_WEB_DATABASE_URL": dsn,
             "IMAGE_WEB_SECRET_KEY": "layout",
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
        return run_browser(data)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        import shutil

        shutil.rmtree(data, ignore_errors=True)
        drop_schema(schema)


def run_browser(data: Path) -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME)
        page = browser.new_page(viewport={"width": 1400, "height": 950})

        page.goto(f"{BASE}/login")
        check("登录页标题正确", "登录" in page.title(), page.title())
        audit(page, "登录页", expect_nav=False)
        check("登录按钮在视口内", page.evaluate(
            """() => { const b=document.querySelector('button[type=submit]').getBoundingClientRect();
                       return b.top >= 0 && b.bottom <= window.innerHeight + 1; }"""))
        check("登录表单可聚焦", page.evaluate(
            """() => { const i=document.querySelector('input[name=email]'); i.focus();
                       return document.activeElement === i; }"""))

        page.fill('input[name="email"]', ADMIN_EMAIL)
        page.fill('input[name="password"]', ADMIN_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_url("**/account?force=1")
        form = page.locator('form[action="/account/password"]')
        form.locator('input[name="current_password"]').fill(ADMIN_PASSWORD)
        form.locator('input[name="new_password"]').fill(NEW_PASSWORD)
        form.locator('input[name="new_password_confirm"]').fill(NEW_PASSWORD)
        form.locator('button[type="submit"]').click()
        page.wait_for_url("**/overview")
        audit(page, "概览")
        check("概览含六张统计卡",
              len(page.query_selector_all(".stat")) == 6,
              str(len(page.query_selector_all(".stat"))))
        check("概览含两张环形图",
              len(page.query_selector_all(".chart-card")) == 2,
              str(len(page.query_selector_all(".chart-card"))))
        check("概览图表无数据时给出空状态", page.evaluate(
            """() => {
              const cards = [...document.querySelectorAll('.chart-card')];
              return cards.every(c => c.querySelector('svg') || c.querySelector('.chart-empty'));
            }"""))
        check("概览首屏无空白占位", page.evaluate(
            """() => document.querySelector('.stat-grid').getBoundingClientRect().height > 60"""))

        blob = b"layout demo image " * 2000
        demo = Path("/tmp/layout-demo.iso")
        demo.write_bytes(blob)
        digest = hashlib.md5(blob).hexdigest()
        page.goto(f"{BASE}/images/upload")
        page.set_input_files("#file-input", str(demo))
        page.fill('input[name="os_name"]', "Debian")
        page.fill('input[name="os_version"]', "12")
        page.fill('input[name="architecture"]', "x86_64")
        page.click("#submit-btn")
        page.wait_for_url("**/images/*", timeout=120000)
        page.wait_for_load_state("networkidle")
        check("演示镜像已创建", digest in page.inner_text("body"))

        second = Path("/tmp/layout-demo2.iso")
        second.write_bytes(b"layout second image " * 1500)
        page.goto(f"{BASE}/images/upload")
        page.set_input_files("#file-input", str(second))
        page.fill('input[name="os_name"]', "Ubuntu")
        page.fill('input[name="os_version"]', "24.04")
        page.fill('input[name="architecture"]', "arm64")
        page.click("#submit-btn")
        page.wait_for_url("**/images/*", timeout=120000)
        page.wait_for_load_state("networkidle")
        check("第二张演示镜像已创建", "Ubuntu" in page.inner_text("body"))

        page.goto(f"{BASE}/images")
        audit(page, "镜像库")
        check("镜像库表格存在", page.query_selector(".data-table") is not None)
        check("导航含 5 个入口（管理员）",
              len(page.query_selector_all(".mainnav a")) == 5,
              str(len(page.query_selector_all(".mainnav a"))))
        check("导航首项为概览",
              page.eval_on_selector(".mainnav a", "el => el.textContent.trim()") == "概览")
        check("当前页高亮", page.query_selector(".mainnav a.active") is not None)

        check("镜像表 11 列", page.evaluate(
            """() => document.querySelectorAll('.image-table thead th').length""") == 11,
            str(page.evaluate("""() => [...document.querySelectorAll('.image-table thead th')].map(e => e.textContent.trim())""")))
        check("镜像表表头符合规格", page.evaluate(
            """() => [...document.querySelectorAll('.image-table thead th')].map(e => e.textContent.trim()).join(',')"""
        ) == "镜像文件,系统,架构,大小,MD5,上传人,部门,描述,存储池,上传日期,下载",
            page.evaluate("""() => [...document.querySelectorAll('.image-table thead th')].map(e => e.textContent.trim()).join(',')"""))
        check("筛选栏存在", page.query_selector("form[data-autofilter]") is not None)
        check("筛选为下拉式（4 组）", page.evaluate(
            """() => document.querySelectorAll('form[data-autofilter] details[data-ms]').length === 4"""),
            str(page.evaluate("""() => document.querySelectorAll('form[data-autofilter] details[data-ms]').length""")))
        check("下拉项名称齐全", page.evaluate(
            """() => [...document.querySelectorAll('.ms-label')].map(e => e.textContent.trim()).join(',')""")
            == "系统,架构,部门,存储池",
            page.evaluate("""() => [...document.querySelectorAll('.ms-label')].map(e => e.textContent.trim()).join(',')"""))
        check("下拉默认显示全部", page.evaluate(
            """() => [...document.querySelectorAll('.ms-value')].map(e => e.textContent.trim()).join(',')""")
            == "全部系统,全部架构,全部部门,全部存储池",
            page.evaluate("""() => [...document.querySelectorAll('.ms-value')].map(e => e.textContent.trim()).join(',')"""))
        check("下拉菜单默认收起", page.evaluate(
            """() => [...document.querySelectorAll('details[data-ms]')].every(d => !d.open)"""))
        check("不再有平铺勾选面板", page.evaluate(
            """() => !document.querySelector('[data-filter-panel]')
                     && !document.querySelector('.filter-check')
                     && !document.querySelector('.filter-options')"""))
        check("筛选不再提供起止日期", page.evaluate(
            """() => document.querySelectorAll('form[data-autofilter] input[type=date], form[data-autofilter] [name=from], form[data-autofilter] [name=to]').length === 0"""))
        check("筛选仍保留关键字与排序", page.evaluate(
            """() => document.querySelectorAll('form[data-autofilter] select[name=sort]').length === 1
                     && document.querySelectorAll('form[data-autofilter] input[name=q]').length === 1"""))
        check("下拉触发器可点击命中", page.evaluate(
            """() => {
              const t = document.querySelector('details[data-ms] > summary');
              const r = t.getBoundingClientRect();
              const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
              return r.height >= 28 && t.contains(hit);
            }"""))
        check("表格未撑破容器", page.evaluate("""() => {
          const wrap = document.querySelector('.table-wrap');
          return wrap.scrollWidth <= wrap.clientWidth + 1;
        }"""))

        page.select_option('form[data-autofilter] select[name="sort"]', "size")
        page.wait_for_url("**/images?*sort=size*", timeout=15000)
        check("改排序下拉自动提交", "sort=size" in page.url, page.url)
        check("自动提交后保留筛选值",
              page.eval_on_selector('select[name="sort"]', "el => el.value") == "size")

        page.click('details[data-ms-name="system"] > summary')
        check("点开下拉后菜单可见", page.evaluate(
            """() => {
              const d = document.querySelector('details[data-ms-name=system]');
              return d.open && d.querySelector('.ms-menu').getBoundingClientRect().height > 0;
            }"""))
        page.click('details[data-ms-name="system"] .ms-opt:has(input[value="Debian"]) .ms-text')
        page.wait_for_url("**/images?*system=Debian*", timeout=15000)
        check("下拉内选中自动提交", "system=Debian" in page.url, page.url)
        check("选中项与排序叠加", "sort=size" in page.url, page.url)
        check("下拉摘要显示已选项", page.evaluate(
            """() => document.querySelector('details[data-ms-name=system] .ms-value').textContent.trim()""") == "Debian",
            page.evaluate("""() => document.querySelector('details[data-ms-name=system] .ms-value').textContent.trim()"""))
        check("选中项在菜单中回显", page.evaluate(
            """() => document.querySelector('details[data-ms-name=system] input[value=Debian]').checked"""))
        check("选中后下拉标记为已筛", page.evaluate(
            """() => document.querySelector('details[data-ms-name=system]').classList.contains('has-value')"""))

        page.click('details[data-ms-name="arch"] > summary')
        page.click('details[data-ms-name="arch"] .ms-opt:has(input[value="x86_64"]) .ms-text')
        page.wait_for_url("**/images?*arch=x86_64*", timeout=15000)
        check("跨组条件叠加", "system=Debian" in page.url and "arch=x86_64" in page.url, page.url)

        page.click('details[data-ms-name="system"] > summary')
        page.click('details[data-ms-name="system"] .ms-opt:has(input[value="Ubuntu"]) .ms-text')
        page.wait_for_url("**/images?*system=Debian*system=Ubuntu*", timeout=15000)
        check("同组多选并集", page.url.count("system=") == 2, page.url)
        check("多选摘要显示项数", page.evaluate(
            """() => document.querySelector('details[data-ms-name=system] .ms-value').textContent.trim()""") == "Debian 等 2 项",
            page.evaluate("""() => document.querySelector('details[data-ms-name=system] .ms-value').textContent.trim()"""))

        page.click('details[data-ms-name="system"] > summary')
        page.click('details[data-ms-name="system"] .ms-all')
        page.wait_for_url("**/images?*arch=x86_64*", timeout=15000)
        check("「全部」清空该组", "system=" not in page.url and "arch=x86_64" in page.url, page.url)

        page.goto(f"{BASE}/images?system=Debian&system=Ubuntu")
        check("同字段多值取并集", "Debian" in page.inner_text(".data-table tbody"), page.url)
        page.goto(f"{BASE}/images?system=Ubuntu")
        check("并集覆盖未命中的值", "Debian" not in page.inner_text(".data-table tbody"), page.url)

        page.fill('form[data-autofilter] input[name="q"]', "layout")
        page.wait_for_url("**/images?*q=layout*", timeout=20000)
        check("搜索框防抖后自动提交", "q=layout" in page.url, page.url)

        page.goto(f"{BASE}/overview")
        check("有数据后概览图表渲染 SVG",
              len(page.query_selector_all(".chart-card svg")) == 2,
              str(len(page.query_selector_all(".chart-card svg"))))
        check("概览图表含图例",
              len(page.query_selector_all(".donut-legend li")) >= 2,
              str(len(page.query_selector_all(".donut-legend li"))))
        check("每张概览图图例百分比合计约 100", page.evaluate("""() => {
          const cards = [...document.querySelectorAll('.chart-card')];
          return cards.every(c => {
            const pct = [...c.querySelectorAll('.donut-legend li .pct')];
            if (!pct.length) return true;
            const sum = pct.map(e => parseFloat(e.textContent)).reduce((a, b) => a + b, 0);
            return Math.abs(sum - 100) <= 1.5;
          });
        }"""))

        page.goto(f"{BASE}/images/upload")
        audit(page, "上传页")
        check("文件输入可交互", page.evaluate(
            """() => { const i=document.querySelector('#file-input'); return !i.disabled && i.offsetParent !== null; }"""))
        check("进度条默认隐藏", page.evaluate(
            """() => document.getElementById('progress-box').hidden === true"""))

        rows = page.query_selector_all(".data-table tbody tr")
        page.goto(f"{BASE}/images")
        rows = page.query_selector_all(".data-table tbody tr")
        check("列表渲染出数据行", len(rows) >= 1, str(len(rows)))
        if rows:
            first_link = rows[0].query_selector("a.file-link")
            check("文件名是链接", first_link is not None)
            first_link.click()
            page.wait_for_load_state("networkidle")
            audit(page, "详情页")
            check("详情页有 MD5", "MD5" in page.inner_text(".detail-grid"))
            check("详情页有上传日期", "上传日期" in page.inner_text(".detail-grid"))
            check("详情页有镜像大小", "镜像大小" in page.inner_text(".detail-grid"))
            check("下载按钮存在", page.query_selector('a[href$="/download"]') is not None)

        for path, label in [
            ("/admin", "后台首页"),
            ("/admin/storage", "存储池"),
            ("/admin/users", "用户管理"),
            ("/admin/users/new", "新建用户"),
            ("/admin/images", "镜像管理"),
            ("/account", "个人设置"),
        ]:
            page.goto(f"{BASE}{path}")
            audit(page, label)

        page.goto(f"{BASE}/admin")
        check("后台含四张图表卡片", len(page.query_selector_all(".chart-card")) >= 4,
              str(len(page.query_selector_all(".chart-card"))))
        check("图表为服务端 SVG", page.query_selector(".donut svg") is not None)
        check("图表含图例", page.query_selector(".donut-legend") is not None)
        check("后台含总量统计", len(page.query_selector_all(".stat")) >= 6,
              str(len(page.query_selector_all(".stat"))))
        check("后台含存储池使用表", page.query_selector(".usage-bar") is not None)
        check("图表未撑破卡片", page.evaluate("""() => {
          const card = document.querySelector('.chart-card');
          const body = card.querySelector('.chart-body');
          return body.getBoundingClientRect().right <= card.getBoundingClientRect().right + 1;
        }"""))

        page.goto(f"{BASE}/admin/storage")
        check("存储池页展示路径", page.query_selector(".mono-cell") is not None)
        check("存储池页有新增表单", page.query_selector('form[action="/admin/storage/pools"]') is not None)

        page.goto(f"{BASE}/images")
        check("表格为固定列宽", page.evaluate(
            """() => getComputedStyle(document.querySelector('.data-table')).tableLayout === 'fixed'"""))
        check("表格含列宽定义", page.query_selector(".data-table colgroup") is not None)
        check("长文件名截断不换行", page.evaluate("""() => {
          const el = document.querySelector('.data-table tbody .file-link');
          if (!el) return true;
          const s = getComputedStyle(el);
          return s.whiteSpace === 'nowrap' && s.textOverflow === 'ellipsis';
        }"""))
        check("行高一致", page.evaluate("""() => {
          const rows = [...document.querySelectorAll('.data-table tbody tr')];
          if (rows.length < 2) return true;
          const h = rows[0].getBoundingClientRect().height;
          return rows.every(r => Math.abs(r.getBoundingClientRect().height - h) < 1.5);
        }"""))

        page.goto(f"{BASE}/admin/users/new")
        check("新建用户含密码字段", page.query_selector('input[name="password"]') is not None)
        check("新建用户含角色选择", page.query_selector('select[name="role"]') is not None)

        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{BASE}/overview")
        audit(page, "移动端概览", mobile=True)
        check("移动端概览图表未撑破",
              page.evaluate("""() => {
                const docW = document.documentElement.clientWidth;
                return [...document.querySelectorAll('.chart-card')]
                  .every(c => c.getBoundingClientRect().right <= docW + 1.5);
              }"""))
        page.goto(f"{BASE}/images")
        audit(page, "移动端镜像库", mobile=True)
        check("移动端表格可横向滚动容器",
              page.evaluate("""() => { const w=document.querySelector('.table-wrap');
                                        return w && getComputedStyle(w).overflowX === 'auto'; }"""))
        check("移动端下拉筛选不溢出",
              page.evaluate("""() => {
                const docW = document.documentElement.clientWidth;
                const triggers = [...document.querySelectorAll('.ms-trigger')];
                return triggers.length === 4 &&
                       triggers.every(t => t.getBoundingClientRect().right <= docW + 1);
              }"""))
        check("移动端下拉菜单不超出屏幕",
              page.evaluate("""() => {
                const d = document.querySelector('details[data-ms-name=system]');
                d.open = true;
                const r = d.querySelector('.ms-menu').getBoundingClientRect();
                d.open = false;
                return r.left >= -1 && r.right <= document.documentElement.clientWidth + 1;
              }"""))
        mobile_ctx = browser.new_context(viewport={"width": 390, "height": 844})
        mobile_page = mobile_ctx.new_page()
        mobile_page.goto(f"{BASE}/login")
        audit(mobile_page, "移动端登录页", mobile=True, expect_nav=False)
        mobile_ctx.close()

        browser.close()
        return 0 if not FAILURES else 1


if __name__ == "__main__":
    code = main()
    print(f"\n布局断言：{'全部通过' if not FAILURES else str(len(FAILURES)) + ' 项失败'}")
    for item in FAILURES:
        print("  -", item)
    sys.exit(code)
