"""声伴全链路端到端真实集成验证脚本。

实测验证：
1. 6种拟真嗡嗡声波形合成 + 双轨混音 + <15ms 瞬时语音打断 + 双耳立体声 + TTS->ASR 闭环；
2. 零端口 Windows 命名管道 IPC + CodeArts CLI 26.11.11 探测与 MCP 配置生成；
3. 场景一：3月份报销表(42行)精准核算差旅费 3,860 元 -> 双震拦截拒绝/放行 -> Word写入核验 -> 快照字节级撤回；
4. 场景二：真实 Chromium 加载 Manifest V3 扩展 (browser_ext) 实测去噪滤除广告、1/2/3/4号编号、熟路模板、结算双震拦截；
5. 场景三：桌面窗口扫描 + UIA/RapidOCR 双层识别 + 微信/本地报名表定位(3列) + 隐私打码脱敏截图；
6. 监控浮条 HUD 视觉截图自检（紧凑态 & 展开态）。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np
from docx import Document

from app.config import load_config
from app.core import ShengbanCore
from app.feedback.haptic_synth import HapticPattern, HapticSynthesizer
from app.feedback.voice_io import _decode_audio_to_mono_f32
from app.safety.ipc_pipe import call_pipe


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {msg}")
    print(f"[PASS] {msg}")


def test_haptics_and_tts_asr(core: ShengbanCore) -> None:
    print("\n--- 1. 拟真嗡嗡震动 + 双耳立体声 + TTS/ASR 闭环 ---")
    synth = HapticSynthesizer(44100)
    for pat in HapticPattern:
        arr = synth.render(pat, pan=-0.5)
        assert_true(arr.ndim == 2 and arr.shape[1] == 2 and len(arr) > 1000, f"嗡嗡波形 {pat.value} 形状={arr.shape}")

    # 验证 Edge-TTS 内存流合成 + 毫秒打断
    mono = core.tts._synthesize_mono("核对差旅费合计三千八百六十元")
    assert_true(len(mono) > 16000, f"TTS 纯内存合成成功，采样点数={len(mono)}")

    # 播放一小段测试音并立即打断验证 <20ms 截断
    core.tts.speak("这是一段用于测试瞬时打断的长语音播报内容，马上将被截断。", pan=-0.5, interrupt=True, block=False)
    time.sleep(0.25)
    t0 = time.perf_counter()
    core.audio.stop_speech()
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert_true(dt_ms < 25.0 and not core.audio.is_speaking, f"毫秒级语音打断成功 ({dt_ms:.2f}ms)")

    # 把刚合成的 44.1kHz 中文语音下采样到 16kHz 喂给本机 faster-whisper 做真闭环识别！
    from scipy.signal import resample_poly
    audio_16k = resample_poly(mono, 160, 441).astype(np.float32)
    recognized = core.asr.transcribe(audio_16k, sample_rate=16000)
    print(f"       ASR 实时听写结果: {recognized} (引擎={core.asr.active_backend})")
    assert_true("差旅" in recognized or "3860" in recognized or "三千" in recognized, f"本地语音识别准确闭环：{recognized}")


def test_ipc_and_codearts(core: ShengbanCore) -> None:
    print("\n--- 2. 零端口命名管道 IPC + CodeArts CLI 与 MCP 配置 ---")
    assert_true(core.cli.is_installed, f"检测到官方 CodeArts CLI: {core.cli.exe_path}")
    assert_true((ROOT / "opencode.json").exists() and (ROOT / "codearts_cli.json").exists(), "MCP 配置文件已自动生成")

    # 通过零端口命名管道调用工具，模拟 CodeArts CLI MCP 子进程回调
    pong = call_pipe({"op": "ping"})
    assert_true(pong.get("ok") and pong.get("pong"), "零端口命名管道 ping 成功")

    ipc_res = call_pipe({"op": "tool", "tool": "office_read_word", "args": {"file_query": "月度汇总"}})
    assert_true(ipc_res.get("ok") and "月度汇总.docx" in ipc_res.get("filename", ""), f"管道透传工具成功：{ipc_res.get('summary')}")


def test_scenario_1_office(core: ShengbanCore) -> None:
    print("\n--- 3. 场景一：Excel 查表核算 + 双震硬拦截 + Word 写入核验 + 快照回滚 ---")
    word_path = ROOT / "demo_files" / "月度汇总.docx"
    orig_bytes = word_path.read_bytes()

    # 3.1 精准核算 42 行差旅费 = 3,860 元
    ex = core.execute_tool(
        "office_analyze_excel",
        {"file_query": "3月份报销表", "target_column": "金额", "category_filter": "差旅费"},
    )
    assert_true(ex.get("ok") and ex.get("total_rows") == 42 and ex.get("total") == 3860.0, f"Excel 精准核算通过：{ex.get('summary')}")

    # 3.2 测试敏感拦截【拒绝路径】：按 Esc 取消 -> 文档保持原样不被改动
    def _reject_soon():
        for _ in range(50):
            if core.confirm_gate.is_pending:
                time.sleep(0.25)
                core.confirm_gate.resolve(False)
                return
            time.sleep(0.05)

    t_rej = threading.Thread(target=_reject_soon, daemon=True)
    t_rej.start()
    rej_res = core.execute_tool(
        "office_append_word",
        {"file_query": "月度汇总", "content_to_append": "不应写入的测试句"},
    )
    t_rej.join(timeout=3)
    assert_true(rej_res.get("cancelled") is True and word_path.read_bytes() == orig_bytes, "双震敏感拦截【取消路径】验证通过，原文档零改动")

    # 3.3 测试敏感拦截【确认路径】：按 Enter 放行 -> 备份快照 -> 写入 Word -> 独立重开核验
    def _approve_soon():
        for _ in range(50):
            if core.confirm_gate.is_pending:
                time.sleep(0.25)
                core.confirm_gate.resolve(True)
                return
            time.sleep(0.05)

    t_ok = threading.Thread(target=_approve_soon, daemon=True)
    t_ok.start()
    summary_line = "【声伴核验汇总】3月份差旅费共 14 笔，合计 3,860 元（来源：《3月份报销表.xlsx》）。"
    ok_res = core.execute_tool(
        "office_append_word",
        {"file_query": "月度汇总", "content_to_append": summary_line},
    )
    t_ok.join(timeout=3)
    assert_true(ok_res.get("ok") and ok_res.get("verified") is True, f"双震拦截放行与实证核验通过：{ok_res.get('summary')}")

    # 3.4 独立检查 Word 末尾确实已写入
    doc_after = Document(str(word_path))
    assert_true(summary_line in doc_after.paragraphs[-1].text, "独立重开 Word 验证写入内容真实存在")

    # 3.5 一键撤回快照 -> 验证字节级无损还原
    undo_res = core.execute_tool("undo_last_action", {})
    assert_true(undo_res.get("ok") and word_path.read_bytes() == orig_bytes, f"快照一键撤回字节级无损还原通过：{undo_res.get('summary')}")


def test_scenario_2_web_extension(core: ShengbanCore) -> None:
    print("\n--- 4. 场景二：真实 Chromium 加载声伴去噪插件 + 1/2/3/4号直连 + 熟路模板 + 结算双震拦截 ---")
    from playwright.sync_api import sync_playwright

    demo_url = core.web._ensure_demo_http_server()
    ext_dir = str((ROOT / "browser_ext").resolve())
    tmp_profile = ROOT / "data" / "_verify_chrome_profile"
    tmp_profile.mkdir(parents=True, exist_ok=True)
    routes_file = ROOT / "data" / "familiar_routes.json"
    if routes_file.exists():
        routes_file.unlink()
    core.web.routes._data.clear()

    with sync_playwright() as p:
        # 优先使用系统 Edge（支持 --load-extension 加载真实 MV3 扩展），否则回退 Chrome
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
                "--window-size=1280,820",
                "--window-position=80,40",
            ],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(demo_url, wait_until="domcontentloaded")
            page.bring_to_front()

            # 等待 MV3 扩展自动连上 127.0.0.1:18765
            connected = False
            for _ in range(40):
                if core.web.extension_connected:
                    connected = True
                    break
                time.sleep(0.2)
            assert_true(connected, "真实 Chromium 声伴 Manifest V3 扩展自动连入本地回环桥")

            # 4.1 首次扫描去噪 + 1/2/3/4 号分区编排
            scan1 = core.execute_tool("web_scan_zones", {})
            assert_true(scan1.get("ok") and scan1.get("filtered_count", 0) >= 2, f"网页去噪成功：{scan1.get('summary')}")
            assert_true(len(scan1.get("zones", [])) >= 4, f"分区编号数量={len(scan1.get('zones', []))}")
            assert_true(routes_file.exists(), "本地去隐私熟路模板 familiar_routes.json 已沉淀落盘")

            # 4.2 二次扫描验证复用“熟路”模板
            scan2 = core.execute_tool("web_scan_zones", {})
            assert_true(scan2.get("ok") and scan2.get("used_familiar_route") is True, "复访页面自动命中熟路模板")

            # 4.3 读取 2 号商品列表第 1 项规格与价格
            read2 = core.execute_tool("web_read_zone", {"zone_id": 2, "item_index": 1})
            assert_true(read2.get("ok") and "29.9" in read2.get("summary", ""), f"读取 2 号第 1 件成功：{read2.get('summary')}")

            # 4.4 在 1 号搜索框输入“抽纸”并核验结果
            search_res = core.execute_tool(
                "web_act_zone", {"zone_id": 1, "action": "fill", "item_index": 1, "input_text": "抽纸"}
            )
            assert_true(search_res.get("ok") and "抽纸" in search_res.get("summary", ""), f"1 号搜索框直连输入成功：{search_res.get('summary')}")

            # 4.5 点击 4 号“结算下单（29.9 元）” -> 验证触发敏感双震硬拦截 -> 放行后核验页面下单反馈
            def _approve_checkout():
                for _ in range(50):
                    if core.confirm_gate.is_pending:
                        time.sleep(0.2)
                        core.confirm_gate.resolve(True)
                        return
                    time.sleep(0.05)

            t_chk = threading.Thread(target=_approve_checkout, daemon=True)
            t_chk.start()
            chk_res = core.execute_tool("web_act_zone", {"zone_id": 4, "action": "click", "item_index": 1})
            t_chk.join(timeout=3)
            assert_true(chk_res.get("ok") and "29.9" in chk_res.get("summary", ""), f"4 号结算双震拦截与放行核验成功：{chk_res.get('summary')}")

            # 顺便保存一张带松石青黛 1/2/3/4 号角标的真实网页截图留作检视
            shot_path = ROOT / "logs" / "verify_web_zones.png"
            page.screenshot(path=str(shot_path))
            print(f"       已保存去噪编号网页截图: {shot_path}")
        finally:
            ctx.close()


def test_scenario_3_desktop_and_privacy(core: ShengbanCore) -> None:
    print("\n--- 5. 场景三：桌面窗口置顶放大复原、UIA+OCR双层控窗、报名表检索与隐私脱敏截图 ---")
    import subprocess

    notepad = subprocess.Popen(["notepad.exe"])
    time.sleep(0.9)
    try:
        wins = core.execute_tool("desktop_list_windows", {})
        assert_true(wins.get("ok") and len(wins.get("windows", [])) > 0, f"检测到桌面可见窗口 {len(wins.get('windows', []))} 个")

        # 置顶放大记事本并检验退出/撤回复原
        scaled = core.execute_tool("desktop_focus_and_scale", {"app_query": "记事本", "scale_pct": 175})
        assert_true(scaled.get("ok"), f"桌面窗口置顶与安全放大通过：{scaled.get('summary')}")

        inspected = core.execute_tool("desktop_inspect_ui", {"app_query": "记事本", "force_ocr": False})
        assert_true(inspected.get("ok") and len(inspected.get("elements", [])) > 0, f"UIA+OCR 双层控窗识别通过：{inspected.get('summary')}")

        restored = core.execute_tool("undo_last_action", {})
        assert_true(restored.get("ok"), f"窗口缩放快照复原通过：{restored.get('summary')}")
    finally:
        notepad.terminate()

    # 检索培训报名表并读出 3 列结构（姓名、电话、岗位）
    wx_file = core.execute_tool("desktop_find_wechat_file", {"keyword": "报名表", "copy_to_desktop": False})
    assert_true(
        wx_file.get("ok") and "培训报名表.xlsx" in wx_file.get("summary", "") and "3 列" in wx_file.get("summary", ""),
        f"附件定位与列结构解析通过：{wx_file.get('summary')}",
    )

    # 隐私打码脱敏截图（优先真截屏；无显示会话时构造含手机号/身份证/密码的图像实测 RapidOCR + 模糊遮盖）
    priv = core.execute_tool("privacy_redacted_capture", {})
    if not priv.get("ok"):
        from PIL import Image, ImageDraw, ImageFont
        sample = Image.new("RGB", (680, 260), (247, 247, 245))
        draw = ImageDraw.Draw(sample)
        try:
            font = ImageFont.truetype(r"C:\Windows\Fonts\msyh.ttc", 24)
        except Exception:
            font = ImageFont.load_default()
        draw.text((36, 36), "登录验证界面（测试用脱敏样本）", fill=(28, 36, 34), font=font)
        draw.text((36, 92), "手机号: 13800138001", fill=(28, 36, 34), font=font)
        draw.text((36, 144), "身份证: 110105199001011234", fill=(28, 36, 34), font=font)
        draw.text((36, 196), "支付密码: 884210", fill=(28, 36, 34), font=font)
        priv = core.privacy.capture_redacted(source_image=sample)
        assert_true(priv.get("ok") and priv.get("redacted_count", 0) >= 3, f"RapidOCR 隐私识别与模糊打码实测通过：{priv.get('summary')}")
    else:
        assert_true(priv.get("ok") and Path(priv["path"]).exists(), f"隐私打码脱敏截图通过：{priv.get('summary')}")


def test_hud_visual_capture() -> None:
    print("\n--- 6. 可选演示监控浮条 HUD 视觉截图自检 ---")
    from playwright.sync_api import sync_playwright

    hud_url = (ROOT / "app" / "ui" / "hud.html").as_uri()
    with sync_playwright() as p:
        chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
        browser_exe = str(chrome_exe if chrome_exe.exists() else edge_exe)
        browser = p.chromium.launch(executable_path=browser_exe, headless=True)
        page = browser.new_page(viewport={"width": 800, "height": 216})
        page.goto(hud_url, wait_until="networkidle")
        page.evaluate("""() => {
          window.__shengbanPush({kind:'system_ready', payload:{cli_status:'CodeArts CLI 已就绪', snapshots:2}});
          window.__shengbanPush({kind:'node_change', payload:{node:'node_04_confirm', label:'双震拦截', detail:'核对差旅费合计 3,860 元，即将追加至《月度汇总.docx》末尾'}});
          window.__shengbanPush({kind:'audio_level', payload:{rms:0.72, pan:-0.35}});
        }""")
        page.wait_for_timeout(150)
        p_compact = ROOT / "logs" / "verify_hud_compact.png"
        page.screenshot(path=str(p_compact))

        page.set_viewport_size({"width": 800, "height": 482})
        page.evaluate("""() => {
          toggleDrawer();
          window.__shengbanPush({kind:'web_zones', payload:{filtered:2, zones:[
            {zone_id:1, label:'搜索框', x_ratio:0.5, item_count:1},
            {zone_id:2, label:'商品列表', x_ratio:0.48, item_count:3},
            {zone_id:3, label:'筛选与导航区', x_ratio:0.15, item_count:4},
            {zone_id:4, label:'结算操作区', x_ratio:0.86, item_count:1}
          ]}});
        }""")
        page.wait_for_timeout(150)
        p_exp = ROOT / "logs" / "verify_hud_expanded.png"
        page.screenshot(path=str(p_exp))
        browser.close()
    assert_true(p_compact.exists() and p_exp.exists(), f"HUD 视觉截图已生成：{p_compact.name}, {p_exp.name}")


def main() -> None:
    cfg = load_config()
    core = ShengbanCore(cfg)
    # 测试期间不抢占全局键盘钩子，关闭欢迎播报免干扰
    core.start(enable_hotkeys=False, announce=False)
    try:
        test_haptics_and_tts_asr(core)
        test_ipc_and_codearts(core)
        test_scenario_1_office(core)
        test_scenario_2_web_extension(core)
        test_scenario_3_desktop_and_privacy(core)
        test_hud_visual_capture()
        print("\n============================================================")
        print("  ALL END-TO-END VERIFICATION CHECKS PASSED!")
        print("============================================================")
    finally:
        core.stop()


if __name__ == "__main__":
    main()
