"""声伴 v2.2 真实桌面边界场景专项实测脚本：
1. Windows Store / MSIX 应用解析（苹果音乐 -> shell:AppsFolder\\AppleInc.AppleMusicWin...）与微信解析；
2. 模糊匹配函数校验（systemo的电台 / systemo 电台 / 大小写与标点容错）；
3. 模拟真实分栏聊天窗口（左侧 25 个联系人干扰项 + 右侧真实聊天消息）：验证空间分栏不饥饿、主区自动 OCR/UIA 读全聊天内容，并由 Kimi-K3.1-Pro 实测「先总结重点 -> 再问要不要逐条细念最近几条消息」；
4. 模拟图文卡片（无原生按钮文本的 canvas/图片式卡片 “systemo的电台”）：验证四层精准点击自动走实时视觉 OCR 命中卡片坐标并触发点击反馈。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.actuators.desktop_controller import _fuzzy_score
from app.config import load_config
from app.core import ShengbanCore


def main() -> None:
    cfg = load_config()
    assert cfg.get("brain.codearts_model") == "huaweicloud-maas/kimi-k3.1-pro", "默认模型应已切换为 kimi-k3.1-pro"

    # 1. 模糊匹配检验
    assert _fuzzy_score("systemo的电台", "systemo 的电台") >= 0.95
    assert _fuzzy_score("systemo的电台", "Systemo电台") >= 0.70
    assert _fuzzy_score("播放", "播放") == 1.0
    print("[1] 模糊匹配校验通过")

    core = ShengbanCore(cfg)
    core.start(enable_hotkeys=False, announce=False)

    demo_dir = ROOT / "demo_files"
    chat_mock = demo_dir / "_tmp_v22_chat_mock.html"
    music_mock = demo_dir / "_tmp_v22_music_mock.html"

    try:
        # 2. 全软件启动解析（含 Microsoft Store 应用 Apple Music + 微信）
        am_path = core.desktop._resolve_app_executable("苹果音乐")
        wx_path = core.desktop._resolve_app_executable("微信")
        print("[2] App 解析: 苹果音乐 =", am_path, "| 微信 =", wx_path)
        assert am_path and ("applemusic" in am_path.lower() or "apple music" in am_path.lower()), f"未解析到 Apple Music: {am_path}"
        assert wx_path and ("weixin" in wx_path.lower() or "wechat" in wx_path.lower())

        # 3. 构造分栏微信风格测试页（左栏 25 个联系人，右栏 5 条真实聊天消息）+ 图文磁贴音乐测试页
        contacts_html = "".join(f"<div class='c'>联系人{i}：刚刚好久不见</div>" for i in range(1, 26))
        chat_mock.write_text(
            f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>微信 - 落月余辉</title>
            <style>
              body {{ margin:0; display:flex; font-family:"Microsoft YaHei",sans-serif; height:100vh; background:#f5f5f5; }}
              .left {{ width:26%; background:#e9e9e9; padding:10px; overflow:hidden; font-size:13px; }}
              .c {{ padding:6px; border-bottom:1px solid #ddd; }}
              .right {{ flex:1; padding:24px 32px; background:#fff; }}
              h2 {{ margin:0 0 16px; border-bottom:1px solid #eee; padding-bottom:10px; }}
              .msg {{ margin:12px 0; padding:12px 16px; border-radius:8px; background:#edf7ed; font-size:18px; line-height:1.6; }}
            </style></head><body>
              <div class="left">{contacts_html}</div>
              <div class="right">
                <h2>落月余辉</h2>
                <div class="msg">落月余辉：周六晚上六点半我们在东直门那家云南菜馆聚餐，你别忘了啊。</div>
                <div class="msg">落月余辉：人均大概一百二十块，我已经提前订好靠窗的包间了。</div>
                <div class="msg">落月余辉：另外明天上午十点前麻烦把三月份报销单发我一下，财务催着报账。</div>
                <div class="msg">落月余辉：到了地铁站打我电话我去接你。</div>
              </div>
            </body></html>""",
            encoding="utf-8",
        )

        # 用 canvas 画一张没有 DOM 按钮文字的“systemo的电台”图文卡片，专测实时视觉 OCR 点击！
        music_mock.write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>Apple Music 模拟卡片页</title>
            <style>
              body { margin:0; font-family:"Microsoft YaHei",sans-serif; background:#fafafa; padding:30px; }
              #status { font-size:20px; color:#14635C; font-weight:bold; margin-bottom:18px; }
              canvas { border:2px solid #ccc; border-radius:10px; cursor:pointer; }
            </style></head><body>
              <div id="status">当前状态：未播放</div>
              <canvas id="card" width="420" height="180"></canvas>
              <script>
                const cv = document.getElementById("card");
                const ctx = cv.getContext("2d");
                ctx.fillStyle = "#ffffff"; ctx.fillRect(0, 0, 420, 180);
                ctx.fillStyle = "#14635C"; ctx.fillRect(24, 24, 120, 120);
                ctx.fillStyle = "#ffffff"; ctx.font = "bold 24px Microsoft YaHei"; ctx.fillText("电台", 58, 94);
                ctx.fillStyle = "#111111"; ctx.font = "bold 30px Microsoft YaHei"; ctx.fillText("systemo的电台", 168, 86);
                ctx.fillStyle = "#666666"; ctx.font = "18px Microsoft YaHei"; ctx.fillText("专属个性化推荐", 168, 124);
                cv.addEventListener("click", () => {
                  document.getElementById("status").textContent = "正在播放：systemo的电台";
                });
              </script>
            </body></html>""",
            encoding="utf-8",
        )

        from playwright.sync_api import sync_playwright
        base_url = core.web._ensure_demo_http_server().rsplit("/", 1)[0]

        with sync_playwright() as p:
            edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            browser_exe = str(edge_exe if edge_exe.exists() else chrome_exe)
            ctx = p.chromium.launch_persistent_context(
                str(ROOT / "data" / "_verify_v2_profile"),
                executable_path=browser_exe,
                headless=False,
                args=["--window-size=1100,720", "--window-position=100,60"],
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                # 3a. 实测空间分栏识屏 + Kimi-K3.1-Pro 聊天总结（先总结 + 问要不要细念）
                page.goto(f"{base_url}/_tmp_v22_chat_mock.html", wait_until="domcontentloaded")
                page.bring_to_front()
                time.sleep(0.5)
                win_chat = core.desktop._find_window("落月余辉")
                assert win_chat is not None, "未找到模拟微信聊天窗口"
                core.desktop._last_hwnd = win_chat["hwnd"]
                core.desktop._last_app_title = "微信 - 落月余辉"

                t0 = time.perf_counter()
                insp = core.desktop.inspect_window_elements(app_query="", force_ocr=False, sweep_scroll=False)
                dt = time.perf_counter() - t0
                all_chat_txt = " ".join(insp.get("content_blocks", [])) + " " + " ".join(e["name"] for e in insp.get("elements", []))
                print(f"[3a] 分栏聊天识屏耗时={dt:.2f}s, blocks={len(insp.get('content_blocks', []))}, elems={len(insp.get('elements', []))}")
                assert dt < 12.0, f"单屏识屏过慢: {dt:.2f}s"
                assert "云南菜" in all_chat_txt and "报销单" in all_chat_txt, f"漏读右侧聊天正文: {all_chat_txt[:300]}"

                # 让 Kimi-K3.1-Pro 亲自总结这个聊天窗口！
                cli_res = core.cli.run_stream(
                    "帮我看看当前微信聊天记录里说了什么？",
                    on_stage=lambda s: print("     [HUD]", s),
                )
                print("[3b] Kimi-K3.1-Pro 聊天总结回复:", cli_res)
                assert cli_res.get("ok"), f"Kimi-K3.1-Pro 调用失败: {cli_res}"
                rep = cli_res.get("reply", "")
                assert ("云南" in rep or "聚餐" in rep) and ("报销" in rep), f"总结缺核心信息: {rep}"
                assert ("念" in rep or "逐条" in rep or "细" in rep or "最近" in rep), f"未主动询问是否细念消息: {rep}"

                # 4. 实测无 DOM 文本的 Canvas 图文卡片 “systemo的电台” 四层视觉 OCR 精准点击
                page.goto(f"{base_url}/_tmp_v22_music_mock.html", wait_until="domcontentloaded")
                page.bring_to_front()
                time.sleep(0.5)
                win_m = core.desktop._find_window("Apple Music 模拟卡片页")
                assert win_m is not None
                core.desktop._last_hwnd = win_m["hwnd"]
                core.desktop._last_app_title = "Apple Music"
                core.desktop._last_elements = []  # 故意清空缓存，验证 Layer 3 实时视觉 OCR 定位！

                clk = core.desktop.click_element(text_query="systemo的电台", action="play")
                print("[4] Canvas 图文卡片实时 OCR 启播结果:", clk)
                assert clk.get("ok"), f"实时 OCR 点击失败: {clk}"
                assert "systemo" in clk.get("clicked", {}).get("name", "").lower() or "电台" in clk.get("clicked", {}).get("name", "")
            finally:
                ctx.close()
    finally:
        for f in (chat_mock, music_mock):
            f.unlink(missing_ok=True)
        core.stop()

    print("\nALL V2.2 EDGE-CASE CHECKS PASSED!")


if __name__ == "__main__":
    main()
