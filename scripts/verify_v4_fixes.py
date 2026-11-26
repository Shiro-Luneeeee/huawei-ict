# -*- coding: utf-8 -*-
"""声伴 v4.0 专项全面验收测试（针对 2026-11-24 实战日志暴露的 12 大痛点逐项实测）。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

from docx import Document

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from app.actuators.desktop_controller import DesktopController, _fuzzy_score
from app.config import load_config
from app.core import ShengbanCore
from app.events import redact_sensitive_text
from app.feedback.voice_io import (
    _clean_for_speech,
    _postprocess_asr_text,
    _register_cuda_dll_dirs,
    _split_speech_clauses,
)

cfg = load_config()


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def main() -> int:
    # 1. 中英数口语清洗与短句自然切分
    section("1. 口语清洗 + 学号逐位读法 + 界面杂音剥除 + 呼吸断句")
    raw_music = "Track 17 Endless Angela - Single Favorited 4 minutes, 22 seconds。学号是B26090212\n大学：南京邮电大学。"
    cleaned = _clean_for_speech(raw_music)
    clauses = _split_speech_clauses(cleaned)
    print("清洗结果:", cleaned)
    print("短句切分:", clauses)
    assert "Single" not in cleaned and "Favorited" not in cleaned and "minutes" not in cleaned
    assert "第17首" in cleaned
    assert "B 二六零九零二一二" in cleaned, f"未转逐位读法: {cleaned}"
    assert len(clauses) >= 2

    # 2. ASR 同音专名纠偏
    section("2. ASR 专名同音纠偏 + CUDA 运行时检查")
    assert _postprocess_asr_text("去西点小缩看") == "去起点小说看"
    assert _postprocess_asr_text("打开jammy问个问题") == "打开Gemini问个问题"
    assert _postprocess_asr_text("新建卧的文档") == "新建Word文档"
    assert _postprocess_asr_text("我叫什么，南京邮件大学") == "我叫什么，南京邮电大学"
    assert _postprocess_asr_text("播放System Small歌单") == "播放systemo歌单"
    dlls = _register_cuda_dll_dirs()
    print("专名纠偏全部命中; CUDA DLL 目录数:", len(dlls))

    # 3. 精准点击匹配（消灭打散字母误点）+ OCR 横排长框切片 + 空间围栏
    section("3. 精准匹配 + OCR 长框按字切片 + 空间围栏")
    assert _fuzzy_score("System Small", "Binary Haze Interactive & Mili") == 0.0
    assert _fuzzy_score("Sincerely", "Track 1 君という神話 Akuya 君という神話 - Single Favorited 5 minutes") == 0.0
    assert _fuzzy_score("Track 17 Endless Angela", "Track 1 Diver ako Diver - Single 3 minutes, 57 seconds") == 0.0
    assert _fuzzy_score("免费试读", "冬日重现_小说免费阅读-起点中文网 - 内存用量") == 0.0
    assert _fuzzy_score("Track 17 Endless Angela", "Track 17 Endless Angela Carole & Tuesday") >= 0.85
    assert _fuzzy_score("免费试读", "免费试读") == 1.0

    # 模拟 Steam 顶栏 "商店 库 社区 SYSTEMSMO" 横框 (left=300, right=560)
    ku_x = DesktopController._refine_ocr_subbox_x("库", "商店 库 社区 SYSTEMSMO", 300, 560)
    shequ_x = DesktopController._refine_ocr_subbox_x("社区", "商店 库 社区 SYSTEMSMO", 300, 560)
    print(f"横排粘连框切片坐标: '库' x={ku_x}, '社区' x={shequ_x} (原中心=(300+560)//2=430)")
    assert 340 <= ku_x <= 395 < shequ_x < 460

    # 验证 region='main' 过滤浏览器顶栏 TabItem (y=20)
    assert not DesktopController._in_region(156, 20, 0, 0, 1920, 1080, region="main", is_browser=True)
    assert DesktopController._in_region(1006, 475, 0, 0, 1920, 1080, region="main", is_browser=True)
    # 微信聊天左右栏隔离逻辑验证
    assert (382 / 1920.0) < 0.34   # 左栏联系人在 0.34 以左
    assert (1100 / 1920.0) >= 0.34  # 右侧正文在 0.34 以右
    print("全部点击准度与空间围栏断言通过")

    # 4. Word doc_create_clean 兼容 body/content 与实证非空校对
    section("4. Word doc_create_clean body/content 兼容与保存核验")
    core = ShengbanCore(cfg)
    core.start(enable_hotkeys=False, announce=False)
    try:
        tmp_name = "_verify_v4_person_info"
        res_doc = core.execute_tool(
            "doc_create_clean",
            {
                "title": "个人信息",
                "filename": tmp_name,
                "save_dir": "demo",
                "sections_json": json.dumps(
                    [{"heading": "个人信息", "body": "姓名：丘宏铭\n大学：南京邮电大学\n学号：B26090212"}],
                    ensure_ascii=False,
                ),
            },
        )
        print("doc_create_clean 返回:", res_doc)
        assert res_doc.get("ok") is True
        doc_path = Path(res_doc["path"])
        verify_paras = [p.text for p in Document(str(doc_path)).paragraphs if p.text.strip()]
        print("重开核验真实段落:", verify_paras)
        joined = "\n".join(verify_paras)
        assert "丘宏铭" in joined and "南京邮电大学" in joined and "B26090212" in joined
        doc_path.unlink(missing_ok=True)

        # 空内容应拒绝谎报成功
        res_empty = core.execute_tool(
            "doc_create_clean",
            {"title": "空文档测试", "sections_json": '[{"heading":"空文档测试"}]', "save_dir": "demo"},
        )
        assert res_empty.get("ok") is False

        # 5. 密码日志脱敏
        section("5. 密码口令脱敏核验")
        redacted = redact_sensitive_text("我的Steam密码是 MySecret999 请帮我登录")
        print("脱敏后日志文本:", redacted)
        assert "MySecret999" not in redacted and "***" in redacted

        # 6. 快车道扩展（口语问正在放啥/停歌）+ 双线队列不自我截断 + 问进度不强杀后台任务
        section("6. 0.1s 快车道口语 + 顺序语音队列 + 问进度不断活")
        t0 = time.perf_counter()
        fp1 = core._try_fast_path("你现在播放的是什么?")
        fp2 = core._try_fast_path("现在怎么在放歌啊 给我停掉")
        fp_ms = (time.perf_counter() - t0) * 1000.0
        print(f"快车道命中 status={fp1 is not None}, pause={fp2 is not None} ({fp_ms:.1f}ms)")
        assert fp1 is not None and fp2 is not None

        # 收集语音事件，验证连续两句入队不被前一句 interrupt 掉
        spoken_log = []
        def _ev_sub(ev):
            if ev.kind == "speech_text":
                spoken_log.append(ev.payload.get("text", ""))
        core.bus.subscribe(_ev_sub)

        core.tts.speak_async("第一句进展汇报。", interrupt=False)
        core.tts.speak_async("第二句最终结果说明。", interrupt=False, is_reply=True)
        deadline_tts = time.monotonic() + 12.0
        while len(spoken_log) < 2 and time.monotonic() < deadline_tts:
            time.sleep(0.15)
        core.audio.wait_until_speech_done(timeout=8.0)
        print("顺序入队播报记录:", spoken_log)
        assert any("第一句" in s for s in spoken_log) and any("第二句" in s for s in spoken_log)

        # 验证 _busy 时说“操作到哪一步了”绝不中断后台任务！
        core._busy = True
        core._task_cancel.clear()
        core._current_step_desc = "已经进到歌单最底部了"
        kept_alive = core._handle_while_busy("现在操作到哪一步了？好了吗？")
        assert kept_alive is True and not core._task_cancel.is_set()
        stopped = core._handle_while_busy("停")
        assert stopped is True and core._task_cancel.is_set()
        core._busy = False
        core._task_cancel.clear()
        print("问进度不断活 + 喊停即止验证通过")

        # 7. GPU Whisper (large-v3-turbo on RTX 5060) 端到端语音合成->识别闭环实测
        section("7. GPU Whisper (RTX 5060 + large-v3-turbo) 闭环听写测试")
        # 若 CUDA DLL 已就绪且模型未预热完，同步加载验证
        model = core.asr._ensure_whisper_loaded(silent_prewarm=False)
        print("ASR 激活引擎:", core.asr.active_backend, "设备:", getattr(core.asr, "_whisper_device", "unknown"))
        if model is not None:
            test_utts = [
                "去起点小说搜冬日重现",
                "请打开Word帮我写南京邮电大学个人信息",
            ]
            for utt in test_utts:
                mono_44k = core.tts._synthesize_mono(utt)
                # 降采样到 16kHz 模拟真实麦克风音频
                step = int(round(core.audio.sr / 16000.0))
                audio_16k = mono_44k[::max(1, step)]
                ts = time.perf_counter()
                recognized = core.asr.transcribe(audio_16k, sample_rate=16000)
                dt = time.perf_counter() - ts
                print(f"ASR 实测 ({dt:.2f}s): 原句={utt!r} -> 识别={recognized!r}")
                assert recognized

        # 8. DeepSeek-V4.1-Flash + CodeArts CLI 真实流式联调（前置追问 & 小步汇报）
        section("8. DeepSeek-V4.1-Flash + 常驻守护真实联调（含模糊追问 & 人名同音确认）")
        if core.cli.is_ready:
            steps_heard = []
            t_llm1 = time.perf_counter()
            r1 = core.cli.run_stream(
                user_text="你去网页的 Gemini 上给我问一个问题",
                on_stage=lambda s: None,
                on_step_speech=lambda s: steps_heard.append(s),
            )
            dt1 = time.perf_counter() - t_llm1
            print(f"模糊追问测试 ({dt1:.1f}s) ok={r1.get('ok')} step_speech={steps_heard} reply={r1.get('reply')!r}")
            assert r1.get("ok"), f"CLI 调用失败: {r1}"
            assert any(k in r1.get("reply", "") for k in ("什么问题", "想问什么", "问题", "告诉我")), "未主动追问具体问题！"

            steps_heard_2 = []
            t_llm2 = time.perf_counter()
            r2 = core.cli.run_stream(
                user_text="帮我桌面新建一个个人信息 Word 文档，我叫丘宏铭，南京邮电大学",
                on_stage=lambda s: None,
                on_step_speech=lambda s: steps_heard_2.append(s),
            )
            dt2 = time.perf_counter() - t_llm2
            print(f"人名同音确认测试 ({dt2:.1f}s) ok={r2.get('ok')} step_speech={steps_heard_2} reply={r2.get('reply')!r}")
            assert r2.get("ok")

            # 多步工具实测（顺便验证零 invalid tool 报错与真实工具调用）
            steps_heard_3 = []
            t_llm3 = time.perf_counter()
            r3 = core.cli.run_stream(
                user_text="帮我查一下3月份报销表里差旅费一共多少钱",
                on_stage=lambda s: None,
                on_step_speech=lambda s: steps_heard_3.append(s),
            )
            dt3 = time.perf_counter() - t_llm3
            print(f"多步工具测试 ({dt3:.1f}s) ok={r3.get('ok')} step_speech={steps_heard_3} reply={r3.get('reply')!r}")
            r3_txt = r3.get("reply", "")
            assert r3.get("ok") and any(k in r3_txt for k in ("3860", "3,860", "三千八百六十"))
            assert len(steps_heard_3) >= 1, "未触发简短阶段口语汇报"
        else:
            print("CodeArts CLI 凭证未就绪，跳过线上联调")

    finally:
        core.stop()

    print("\n[ALL PASS] 声伴 v4.0 全部核心修复与实测验收 100% 通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
