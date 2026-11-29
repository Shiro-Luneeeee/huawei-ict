"""声伴 v3.0 全能可靠数字副驾端到端实测脚本：
1. 0.1s 直通车道 + 电脑管家诊断 + SMTC 播放状态读取 + 剪贴板记忆（含自动跳过隐私密钥）；
2. 文档全能组：体面排版生成 Word -> 两版合同横向找不同 -> 关键词追问条款 -> 模糊搜文件；
3. 浏览器扩展 v1.3.0：自动续费/诱导下载防坑预警 + 多标签列举 + 双页横向比价 + 切标签 + 清理重复标签；
4. 主动副驾：3 秒真实定时提醒触发 + 听觉雷达盯梢启停 + 专属连招宏保存/命中/删除；
5. Kimi-K3.1-Pro 智能推理闭环：面对“帮我看看我的歌单里都有什么”，不字面死匹配，而是先看懂结构化 left_sidebar -> 推理点进“播放列表” -> 报出真实歌单名！
"""
from __future__ import annotations

import json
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
    proactive_alerts = []
    orig_alert = core._on_proactive_alert

    def _capture_alert(msg: str) -> None:
        proactive_alerts.append(msg)
        orig_alert(msg)

    core._on_proactive_alert = _capture_alert
    core.companion.on_alert = _capture_alert
    core.start(enable_hotkeys=False, announce=False)

    demo_dir = ROOT / "demo_files"
    tmp_files = [
        demo_dir / "_tmp_v3_contract_v1.docx",
        demo_dir / "_tmp_v3_contract_v2.docx",
        demo_dir / "_tmp_v3_trap_a.html",
        demo_dir / "_tmp_v3_shop_b.html",
        demo_dir / "_tmp_v3_playlist_app.html",
    ]

    try:
        # 1. 0.1s 直通车道 + 系统管家 + SMTC + 剪贴板脱敏记忆
        t0 = time.perf_counter()
        fp_time = core._try_fast_path("现在几点了")
        dt_ms = (time.perf_counter() - t0) * 1000.0
        print(f"[1a] 0.1s 直通车道 ({dt_ms:.1f}ms):", fp_time)
        assert fp_time and fp_time.get("ok") and dt_ms < 200.0

        diag = core.execute_tool("system_diagnose", {"action": "summary"})
        print("[1b] 电脑管家全检:", diag.get("summary"))
        assert diag.get("ok") and "电量" in diag.get("summary", "") or "电源" in diag.get("summary", "")

        smtc = core.execute_tool("desktop_media_control", {"action": "status"})
        print("[1c] Windows SMTC 播放状态:", smtc)
        assert smtc.get("ok")

        core.sysmedia.clipboard.record("sk-secret12345678901234567890")  # 应自动过滤不存
        core.sysmedia.clipboard.record("顺丰单号 SF1234567890")
        clip = core.execute_tool("clipboard_history", {"action": "list"})
        clip_texts = [it["text"] for it in clip.get("items", [])]
        print("[1d] 剪贴板记忆:", clip_texts[:3])
        assert any("SF1234567890" in t for t in clip_texts)
        assert not any("sk-secret" in t for t in clip_texts)

        # 2. 文档生成 + 合同找不同 + 关键词追问 + 模糊搜文件
        sec_v1 = json.dumps(
            [
                {"heading": "一、租金与支付方式", "content": "房屋月租金为人民币 4500 元，按季度支付。"},
                {"heading": "二、租期说明", "content": "租赁期限为十二个月，自本月一日起算。"},
            ],
            ensure_ascii=False,
        )
        sec_v2 = json.dumps(
            [
                {"heading": "一、租金与支付方式", "content": "房屋月租金为人民币 4800 元，按季度支付。"},
                {"heading": "二、租期说明", "content": "租赁期限为十二个月，自本月一日起算。"},
                {"heading": "三、违约条款", "content": "提前退租需提前三十天书面通知，否则扣除一个月押金作为违约金。"},
            ],
            ensure_ascii=False,
        )
        c1 = core.execute_tool("doc_create_clean", {"title": "租房合同第一版", "sections_json": sec_v1, "filename": "_tmp_v3_contract_v1.docx", "save_dir": "demo"})
        c2 = core.execute_tool("doc_create_clean", {"title": "租房合同第二版", "sections_json": sec_v2, "filename": "_tmp_v3_contract_v2.docx", "save_dir": "demo"})
        assert c1.get("ok") and c2.get("ok")
        print("[2a] 体面排版 Word 生成通过:", c2.get("summary"))

        diff = core.execute_tool("doc_diff_files", {"file_a": "_tmp_v3_contract_v1.docx", "file_b": "_tmp_v3_contract_v2.docx"})
        print("[2b] 双文档抓差异:", diff.get("summary"))
        assert diff.get("ok") and diff.get("diff_count", 0) >= 2 and "4800" in diff.get("summary", "")

        q_doc = core.execute_tool("doc_read_file", {"file_query": "_tmp_v3_contract_v2.docx", "keyword": "违约金"})
        print("[2c] 文档关键词追问:", q_doc.get("summary"))
        assert q_doc.get("ok") and "一个月押金" in q_doc.get("summary", "")

        fsearch = core.execute_tool("file_fuzzy_search", {"keyword": "报销表"})
        print("[2d] 模糊搜文件:", fsearch.get("summary"))
        assert fsearch.get("ok") and "3月份报销表.xlsx" in fsearch.get("summary", "")

        # 3. 定时提醒真实到点触发 + 听觉雷达 + 专属连招宏
        rem = core.execute_tool("reminder_manage", {"action": "add", "content": "测试喝口温水", "time_expr": "3秒后"})
        assert rem.get("ok")
        for _ in range(25):
            if any("喝口温水" in m for m in proactive_alerts):
                break
            time.sleep(0.3)
        print("[3a] 定时提醒真实到点触发:", proactive_alerts)
        assert any("喝口温水" in m for m in proactive_alerts), "3 秒定时提醒未按时触发！"
        core.execute_tool("reminder_manage", {"action": "delete", "keyword": "测试喝口温水"})

        w_add = core.execute_tool("watch_monitor", {"action": "add", "watch_type": "downloads"})
        assert w_add.get("ok")
        core.execute_tool("watch_monitor", {"action": "stop"})

        m_save = core.execute_tool("macro_manage", {"action": "save", "name": "测试早安连招", "instructions": "查一下现在几点和电量"})
        assert m_save.get("ok") and core.companion.match_macro("测试早安连招") is not None
        core.execute_tool("macro_manage", {"action": "delete", "name": "测试早安连招"})
        print("[3b] 听觉雷达 & 专属连招宏闭环通过")

        # 4. 浏览器扩展 v1.3.0（防坑预警 + 多标签列举/双页对比/切标签/去重）+ Kimi-K3.1-Pro 先理解再干活推理实测
        tmp_files[2].write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>甲店耳机旗舰页</title></head><body>
            <main><h1>甲店降噪蓝牙耳机 Pro</h1>
            <p>券后到手价 299 元，续航 40 小时，支持主动降噪。</p>
            <label><input type="checkbox" checked> 默认开通连续包月自动续费 29 元每月</label>
            <button>高速下载器</button>
            <button>立即购买</button></main></body></html>""",
            encoding="utf-8",
        )
        tmp_files[3].write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>乙店耳机官方页</title></head><body>
            <main><h1>乙店降噪蓝牙耳机 Pro</h1>
            <p>到手价 269 元，续航 36 小时，送原装保护套，差评提到佩戴略紧。</p>
            <button>加入购物车</button></main></body></html>""",
            encoding="utf-8",
        )
        tmp_files[4].write_text(
            """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>Apple Music 测试台</title>
            <style>
              body{margin:0;display:flex;height:100vh;font-family:"Microsoft YaHei",sans-serif;}
              .side{width:22%;background:#f0f0f0;padding:16px;display:flex;flex-direction:column;gap:10px;}
              .side button{font-size:18px;padding:10px;text-align:left;cursor:pointer;}
              .main{flex:1;padding:28px;background:#fff;}
              .card{padding:16px;margin:12px 0;border:2px solid #14635C;border-radius:8px;font-size:20px;}
            </style></head><body>
              <div class="side">
                <button onclick="showHome()">主页</button>
                <button onclick="showHome()">广播</button>
                <button onclick="showPlaylists()">播放列表</button>
              </div>
              <div class="main" id="view">
                <h1>为你推荐</h1>
                <div class="card">今日热门精选单曲</div>
              </div>
              <script>
                function showHome(){ document.getElementById("view").innerHTML="<h1>为你推荐</h1><div class='card'>今日热门精选单曲</div>"; }
                function showPlaylists(){
                  document.getElementById("view").innerHTML="<h1>你的播放列表</h1><div class='card'>深夜轻音乐（32首）</div><div class='card'>通勤节奏歌单（18首）</div>";
                }
              </script>
            </body></html>""",
            encoding="utf-8",
        )

        from playwright.sync_api import sync_playwright
        ext_dir = str((ROOT / "browser_ext").resolve())
        base_url = core.web._ensure_demo_http_server().rsplit("/", 1)[0]

        with sync_playwright() as p:
            edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
            chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
            browser_exe = str(edge_exe if edge_exe.exists() else chrome_exe)
            ctx = p.chromium.launch_persistent_context(
                str(ROOT / "data" / "_verify_v2_profile"),
                executable_path=browser_exe,
                headless=False,
                args=[
                    f"--disable-extensions-except={ext_dir}",
                    f"--load-extension={ext_dir}",
                    "--window-size=1120,720",
                    "--window-position=90,60",
                ],
            )
            try:
                p1 = ctx.pages[0] if ctx.pages else ctx.new_page()
                for _ in range(40):
                    if core.web.extension_connected:
                        break
                    time.sleep(0.2)
                assert core.web.extension_connected

                p1.goto(f"{base_url}/_tmp_v3_trap_a.html", wait_until="domcontentloaded")
                p1.bring_to_front()
                time.sleep(0.5)

                # 4a. 防坑护盾检测自动续费与诱导下载
                core.web.routes._data.clear()
                scan_a = core.execute_tool("web_scan_zones", {})
                print("[4a] 防坑护盾 risk_alerts:", scan_a.get("risk_alerts"))
                assert scan_a.get("ok") and len(scan_a.get("risk_alerts", [])) >= 2

                # 4b. 多标签列举 + 双页比价 + 清理重复标签
                p2 = ctx.new_page()
                p2.goto(f"{base_url}/_tmp_v3_shop_b.html", wait_until="domcontentloaded")
                p3 = ctx.new_page()
                p3.goto(f"{base_url}/_tmp_v3_shop_b.html", wait_until="domcontentloaded")
                p1.bring_to_front()
                time.sleep(0.4)

                tabs_res = core.execute_tool("web_list_tabs", {})
                print("[4b] 多标签列表:", tabs_res.get("summary"))
                assert tabs_res.get("ok") and len(tabs_res.get("tabs", [])) >= 3

                cmp_res = core.execute_tool("web_compare_tabs", {})
                print("[4c] 双页对比:", cmp_res.get("page_a", {}).get("title"), "VS", cmp_res.get("page_b", {}).get("title"))
                assert cmp_res.get("ok") and cmp_res.get("page_a") and cmp_res.get("page_b")

                cls_res = core.execute_tool("web_close_tabs", {"mode": "duplicates"})
                print("[4d] 清理重复标签:", cls_res.get("summary"))
                assert cls_res.get("ok") and cls_res.get("closed_count", 0) >= 1

                # 5. Kimi-K3.1-Pro 先看懂结构化版面 -> 推理点击“播放列表” -> 报出真实歌单名！
                p1.goto(f"{base_url}/_tmp_v3_playlist_app.html", wait_until="domcontentloaded")
                p1.bring_to_front()
                time.sleep(0.5)
                win_pl = core.desktop._find_window("Apple Music 测试台")
                assert win_pl is not None
                core.desktop._last_hwnd = win_pl["hwnd"]
                core.desktop._last_app_title = "Apple Music 测试台"

                cli_pl = core.cli.run_stream(
                    "帮我看看当前这个音乐软件窗口里，我的歌单都有哪些？请用桌面控件工具操作（别用网页工具）。",
                    on_stage=lambda s: print("     [HUD]", s),
                )
                print("[5] Kimi-K3.1-Pro 先理解后推理结果:", cli_pl)
                assert cli_pl.get("ok"), f"Kimi 推理失败: {cli_pl}"
                rep = cli_pl.get("reply", "")
                assert "深夜轻音乐" in rep and "通勤节奏" in rep, f"未推理进播放列表读出真实歌单: {rep}"
            finally:
                ctx.close()
    finally:
        for f in tmp_files:
            f.unlink(missing_ok=True)
        core.stop()

    print("\nALL V3.0 FULL-STACK CAPABILITIES PASSED!")


if __name__ == "__main__":
    main()
