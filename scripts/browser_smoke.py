"""构建时点一次浏览器：Playwright 用镜像里的 Chromium 开一页、读文字、截一张图。

浏览器型数据源全靠它。起不来（缺共享库、沙箱、和 Playwright 不配）就让构建失败，
而不是上线后每天定时采集时才发现。启动参数要和 kb/browser_runtime.py 的
launch_options() 一致：容器以 root 运行，带 --no-sandbox。

用法：python browser_smoke.py <浏览器可执行文件> [必须在的字体文件...]
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright

READY = "browser ready 浏览器可用"


def main(executable: str, fonts: list[str]) -> None:
    missing = [font for font in fonts if not Path(font).is_file()]
    if missing:
        raise SystemExit("字体没装上：" + "，".join(missing))
    with tempfile.TemporaryDirectory() as folder, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=executable, headless=True, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.set_content(f'<title>smoke</title><p id="ready">{READY}</p>')
            text = page.text_content("#ready")
            if text != READY:
                raise SystemExit(f"页面读出来的文字不对：{text!r}")
            shot = Path(folder) / "smoke.png"
            page.screenshot(path=str(shot))
            if not shot.is_file() or not shot.stat().st_size:
                raise SystemExit("截图失败")
            print(f"browser ok: {browser.version}")
        finally:
            browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2:])
