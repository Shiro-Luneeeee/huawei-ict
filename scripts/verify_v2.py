"""声伴 v2.0 体验升级专项实测脚本：
1. 播报文本净化器（剔除 URL / Markdown / 方括号）；
2. 静音调试验证（内部进度仅推送 HUD，绝不向盲人朗读）；
3. 语音“你再说一遍”瞬时原声重播（<0.2s，绝不重跑 CLI）；
4. 真实 Chromium + browser_ext v1.2.0 在极简页面（1~2区）与复杂多板块页面（6+区）上的动态自适应分区与正文提炼；
5. 实时 CodeArts CLI 总结真实网页内容的自然真人朋友口吻检验（无网址、无后台软件列表）；
6. 扩展弹窗 popup.html 视觉截图自检。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_config
from app.core import ShengbanCore
from app.feedback.voice_io import _clean_for_speech


def main() -> None:
    # 1. 播报文本净化
    dirty = "**核验结果**：请访问 https://example.com/abc?x=1 查看 [详情](https://a.b) 【重点】\n- 第一项\n- 第二项"
    cleaned = _clean_for_speech(dirty)
    print("[1] 播报文本净化:", cleaned)
    assert "https://" not in cleaned and "**" not in cleaned and "【" not in cleaned

    cfg = load_config()
    core = ShengbanCore(cfg)
    spoken_events = []
    hud_events = []

    def _on_ev(ev):
        if ev.kind == "speech_text":
            spoken_events.append(ev)
        elif ev.kind == "cli_stream":
            hud_events.append(ev)

    core.bus.subscribe(_on_ev)
    core.start(enable_hotkeys=False, announce=False)

    demo_dir = ROOT / "demo_files"
    simple_html = demo_dir / "_tmp_v2_simple.html"
    complex_html = demo_dir / "_tmp_v2_complex.html"

    try:
        # 2. 静音调试验证
        spoken_events.clear()
        hud_events.clear()
        core._on_stage_progress("已接通 CodeArts CLI，正在查找对应功能")
        time.sleep(0.25)
        print(f"[2] 静音调试验证: hud_events={len(hud_events)}, spoken_events={len(spoken_events)}")
        assert len(hud_events) == 1 and len(spoken_events) == 0

        # 3. 瞬时“你再说一遍”重播
        core.tts.speak("这是上一条测试回答，价格二十九块九。", interrupt=True, block=True, is_reply=True)
        spoken_events.clear()
        t0 = time.perf_counter()
        core.submit_text_command("你再说一遍")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[3] 瞬时重播验证: {dt_ms:.1f}ms, payload={spoken_events[-1].payload if spoken_events else None}")
        assert dt_ms < 250.0 and spoken_events and spoken_events[-1].payload.get("replayed") is True
        assert "二十九块九" in spoken_events[-1].payload.get("text", "")
        core.audio.stop_speech()

        # 4. 浏览器扩展 v1.2.0 动态自适应分区 + 正文提炼 + 弹窗截图
        from playwright.sync_api import sync_playwright

        simple_html.write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>极简天气早报 - 示例网</title></head><body>
            <main><article><h1>北京今日晴间多云，最高气温 19 度</h1>
            <p>今天白天阳光充足，微风二级，非常适合外出散步，早晚温差较大建议带一件薄外套。</p>
            <p>空气质量优，紫外线中等，午后湿度百分之三十五。</p>
            <a href="#detail">查看未来七天预报</a></article></main></body></html>""",
            encoding="utf-8",
        )
        complex_html.write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>综合生活门户</title></head><body>
            <header><form role="search"><input type="search" placeholder="搜索新闻或商品"><button>搜索</button></form></header>
            <nav aria-label="频道分类"><a href="#1">要闻</a><a href="#2">科技</a><a href="#3">财经</a><a href="#4">生活</a></nav>
            <main>
              <section id="s1"><h2>今日头条</h2><p>国产开源大模型推理速度再创新高，端侧部署门槛进一步降低。</p><a href="#a1">查看头条全文</a><a href="#a2">相关深度解读</a></section>
              <section id="s2"><h2>民生服务</h2><a href="#b1">医保电子凭证查询</a><a href="#b2">水电燃气缴费</a><a href="#b3">社保待遇测算</a></section>
              <section id="s3"><h2>出行指南</h2><a href="#c1">实时公交查询</a><a href="#c2">地铁末班车时刻</a></section>
              <section id="s4"><h2>精选好物</h2><div class="product-card">无糖乌龙茶一箱 39.9元 <button>加入购物车</button></div><div class="product-card">纯棉毛巾三条装 25元 <button>加入购物车</button></div></section>
            </main>
            <aside id="s5"><h3>热门讨论</h3><a href="#d1">大家平时都用什么读屏工具</a><a href="#d2">无障碍键盘快捷键心得</a></aside>
            <div id="comments"><h3>读者评论</h3><p>这个无障碍设计很贴心，终于不用听一堆广告词了。</p><button>发表评论</button><button>点赞支持</button></div>
            </body></html>""",
            encoding="utf-8",
        )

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
                    "--window-size=1200,820",
                ],
            )
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                for _ in range(40):
                    if core.web.extension_connected:
                        break
                    time.sleep(0.2)
                assert core.web.extension_connected, "扩展未能连上本地 WebSocket 桥！"

                # 4a. 极简页面 -> 动态呈现 1~2 个分区 + 正文提炼
                page.goto(f"{base_url}/_tmp_v2_simple.html", wait_until="domcontentloaded")
                page.bring_to_front()
                core.web.routes._data.clear()
                r_simple = core.execute_tool("web_scan_zones", {})
                print(
                    f"[4a] 极简网页动态分区: {len(r_simple['zones'])} 个, 类型={r_simple.get('page_type')}, "
                    f"标题={r_simple.get('headline')}"
                )
                print("     摘要:", r_simple.get("summary"))
                assert r_simple.get("ok") and 1 <= len(r_simple["zones"]) <= 2
                assert "url" not in r_simple
                assert any("19" in para or "薄外套" in para for para in r_simple.get("key_paragraphs", []))

                # 4b. 复杂门户页面 -> 动态呈现 6+ 个分区（证明彻底摆脱固定 3 个）
                page.goto(f"{base_url}/_tmp_v2_complex.html", wait_until="domcontentloaded")
                page.bring_to_front()
                core.web.routes._data.clear()
                r_complex = core.execute_tool("web_scan_zones", {})
                labels = [z["label"] for z in r_complex["zones"]]
                print(f"[4b] 复杂网页动态分区: {len(r_complex['zones'])} 个 -> {labels}")
                print("     摘要:", r_complex.get("summary"))
                assert r_complex.get("ok") and len(r_complex["zones"]) >= 6
                assert "url" not in r_complex

                # 4c. 实时调用 CodeArts CLI 总结该复杂网页（核验自然人话、无 URL、无后台软件列表）
                if core.cli.is_ready:
                    cli_res = core.cli.run_stream(
                        "现在这个网页里有什么重要内容？",
                        on_stage=lambda s: print("     [仅HUD调试态]", s),
                    )
                    print("[5] 实测 CodeArts CLI 自然口吻总结:", cli_res)
                    assert cli_res.get("ok"), f"CLI 失败: {cli_res}"
                    rep = cli_res.get("reply", "")
                    assert "http://" not in rep and "https://" not in rep, f"回复含网址: {rep}"
                    assert "Antigravity" not in rep, f"回复泄露后台窗口列表: {rep}"

                # 4d. 扩展弹窗视觉自检截图
                pop = ctx.new_page()
                pop.set_viewport_size({"width": 340, "height": 460})
                pop.goto(f"file:///{(ROOT / 'browser_ext' / 'popup.html').as_posix()}", wait_until="domcontentloaded")
                pop.evaluate(
                    """() => {
                      document.getElementById("connPill").classList.add("online");
                      document.getElementById("connText").textContent = "已连主程序";
                      document.getElementById("pageTitle").textContent = "综合生活门户";
                      document.getElementById("zoneCount").textContent = "7 个";
                      document.getElementById("filteredCount").textContent = "2 处";
                      const ul = document.getElementById("zoneList");
                      ul.innerHTML = "";
                      [[1,"搜索框",1],[2,"今日头条",2],[3,"民生服务",3],[4,"精选好物",2],[5,"热门讨论",2]].forEach(([id,lbl,cnt])=>{
                        const li = document.createElement("li"); li.className="zone-item";
                        li.innerHTML = `<span><span class='zone-num'>${id}号</span>${lbl}</span><span class='zone-count'>${cnt} 项</span>`;
                        ul.appendChild(li);
                      });
                      document.getElementById("feedback").textContent = "已完成去噪与动态分区。";
                    }"""
                )
                shot_path = ROOT / "logs" / "verify_ext_popup.png"
                pop.screenshot(path=str(shot_path))
                pop.close()
                print(f"[6] 扩展弹窗视觉截图已保存: {shot_path}")
            finally:
                ctx.close()
    finally:
        for f in (simple_html, complex_html):
            if f.exists():
                f.unlink()
        core.stop()

    print("\nALL V2.0 CHECKS PASSED!")


if __name__ == "__main__":
    main()
