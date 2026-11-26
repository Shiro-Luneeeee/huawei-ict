"""专项实测脚本：
1. 本机微信（Weixin.exe）自动识别、清屏最小化无关窗口并拉起置顶；
2. 网页端超宽超长放大页面自动左右/上下巡航读全（触发懒加载并复位）；
3. 桌面端 OCR 强制视觉模式（含 PrintWindow 兜底）在超宽超长窗口上的左右横滑 + 上下纵滑多屏读全。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_config
from app.core import ShengbanCore


def main() -> None:
    cfg = load_config()
    core = ShengbanCore(cfg)
    core.start(enable_hotkeys=False, announce=False)

    demo_dir = ROOT / "demo_files"
    wide_tall_html = demo_dir / "_tmp_wide_tall.html"

    try:
        # 1. 定位微信程序
        exe = core.desktop._resolve_app_executable("微信")
        print("[1] Resolve 微信:", exe)
        assert exe and ("weixin" in exe.lower() or "wechat" in exe.lower() or "微信" in exe)

        # 2. 清屏并拉起/唤醒真实微信
        wx_res = core.execute_tool("desktop_launch_app", {"app_query": "微信", "clear_screen": True, "scale_pct": 175})
        print("[2] Launch/focus 微信:", wx_res)
        assert wx_res.get("ok"), f"Failed to launch WeChat: {wx_res}"

        # 3. 超宽超长页面：同时测网页扩展自动巡航 + 桌面多屏横纵滑读全
        wide_tall_html.write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>超宽超长放大测试页</title>
            <style>
              body { margin: 0; font-family: "Microsoft YaHei", sans-serif; width: 2200px; height: 2200px; background: #fff; color: #111; }
              .box { position: absolute; padding: 24px; border: 3px solid #14635C; font-size: 28px; font-weight: bold; background: #F7F7F5; }
              #tl { left: 40px; top: 40px; width: 520px; }
              #tr { left: 1450px; top: 80px; width: 520px; }
              #bl { left: 60px; top: 980px; width: 620px; }
            </style></head><body>
              <main>
                <div id="tl" class="box"><h1>左上角主标题区域</h1><p>这里是首页第一屏看到的核心说明文字。</p></div>
                <div id="tr" class="box"><h2>右侧溢出区域</h2><p>右侧隐藏价格四百八十元整</p></div>
                <div id="bl" class="box"><h2>底部溢出区域</h2><p id="lazy-slot">正在等待滚动加载...</p></div>
              </main>
              <script>
                window.addEventListener("scroll", () => {
                  if (window.scrollY > 250) {
                    document.getElementById("lazy-slot").textContent = "底部重要通知截止周五下午五点";
                  }
                });
              </script>
            </body></html>""",
            encoding="utf-8",
        )

        from playwright.sync_api import sync_playwright

        ext_dir = str((ROOT / "browser_ext").resolve())
        tmp_profile = ROOT / "data" / "_verify_v2_profile"
        tmp_profile.mkdir(parents=True, exist_ok=True)
        base_url = core.web._ensure_demo_http_server().rsplit("/", 1)[0]

        with sync_playwright() as p:
            edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            browser_exe = str(edge_exe if edge_exe.exists() else chrome_exe)
            ctx = p.chromium.launch_persistent_context(
                str(tmp_profile),
                executable_path=browser_exe,
                headless=False,
                args=[
                    f"--disable-extensions-except={ext_dir}",
                    f"--load-extension={ext_dir}",
                    "--window-size=920,660",
                    "--window-position=120,80",
                ],
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                for _ in range(40):
                    if core.web.extension_connected:
                        break
                    time.sleep(0.2)
                assert core.web.extension_connected, "Extension not connected"

                page.goto(f"{base_url}/_tmp_wide_tall.html", wait_until="domcontentloaded")
                page.bring_to_front()
                time.sleep(0.8)

                # 3a. 网页扩展自动左右+上下巡航读全（并触发懒加载）
                core.web.routes._data.clear()
                wres = core.execute_tool("web_scan_zones", {})
                if not wres.get("ok") or wres.get("headline") != "左上角主标题区域":
                    time.sleep(1.0)
                    wres = core.execute_tool("web_scan_zones", {})
                all_web_txt = " ".join(wres.get("key_paragraphs", []))
                print("[3a] Web swept_scroll:", wres.get("swept_scroll"))
                print("     Web key_paragraphs:", wres.get("key_paragraphs"))
                assert wres.get("ok") and wres.get("swept_scroll", {}).get("swept") is True
                assert "四百八十元" in all_web_txt and "截止周五" in all_web_txt

                # 3b. 桌面端 PrintWindow/ImageGrab + OCR 多屏横纵滑读全（用 920x660 窗口直接触发）
                win = core.desktop._find_window("超宽超长放大测试页")
                assert win is not None, "Test browser window not found"
                core.desktop._last_hwnd = win["hwnd"]
                core.desktop._force_foreground(win["hwnd"])
                time.sleep(0.25)

                dres = core.desktop.inspect_window_elements(app_query="", force_ocr=True, sweep_scroll=True)
                all_desk_txt = (
                    " ".join(dres.get("content_blocks", []))
                    + " "
                    + " ".join(e["name"] for e in dres.get("elements", []))
                )
                print(
                    f"[3b] Desktop sweep: views={dres.get('swept_views')}, "
                    f"H={dres.get('had_horizontal_overflow')}, V={dres.get('had_vertical_overflow')}"
                )
                print("     Captured desktop text:", all_desk_txt[:300])
                assert dres.get("ok") and dres.get("swept_views", 0) >= 3
                assert ("左上角" in all_desk_txt or "核心说明" in all_desk_txt), f"Missing top-left: {all_desk_txt}"
                assert ("四百八十" in all_desk_txt or "右侧" in all_desk_txt), f"Missing right overflow: {all_desk_txt}"
                assert ("底部" in all_desk_txt or "周五" in all_desk_txt), f"Missing bottom overflow: {all_desk_txt}"
            finally:
                ctx.close()
    finally:
        wide_tall_html.unlink(missing_ok=True)
        core.stop()

    print("\nWECHAT + CLEAR-SCREEN + MULTI-VIEWPORT SWEEP ALL PASSED!")


if __name__ == "__main__":
    main()
