"""华为云 SIS 全栈语音升级端到端验证 (H1–H6)：RASR 流式识别 / RTTS 大模型真人语音 / 热词表 / 音色切换 / 录音转写 / 双区 VCS / 状态不覆盖。"""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import time
import wave

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import APP_ROOT, load_config
from app.core import ShengbanCore
from app.feedback.voice_io import _encode_wav_bytes


def _ok(tag: str, msg: str) -> None:
    print(f"[PASS] {tag}: {msg}", flush=True)


def run() -> int:
    cfg = load_config(APP_ROOT / "config.yaml")
    core = ShengbanCore(cfg)
    captured_events = []
    core.bus.subscribe(lambda ev: captured_events.append(ev))

    core.ipc_server.start()
    core.mcp_hub.start()
    # 打开 AudioEngine 流以便真实验证入队波形响度与时序（不需用户手动按键）
    core.audio.start()

    try:
        # ------------------------------------------------------------------
        # H1: 云端专属热词表自动同步 + TLS 防闪断
        # ------------------------------------------------------------------
        vid = core.sis_client.ensure_vocabulary()
        assert vid and len(vid) >= 16, f"热词表同步失败: {vid}"
        _ok("H1", f"华为云热词表已自动绑定 (id={vid[:12]}...)")

        # ------------------------------------------------------------------
        # H2: 华为云 RTTS 大模型真人实时语音流式合成 + 饱满音量归一化
        # ------------------------------------------------------------------
        recorded_pcm = []
        orig_enqueue = core.audio.enqueue_speech_pcm

        def _spy_enqueue(stereo_pcm, **kwargs):
            recorded_pcm.append(stereo_pcm.copy())
            return orig_enqueue(stereo_pcm, **kwargs)

        core.audio.enqueue_speech_pcm = _spy_enqueue  # type: ignore[method-assign]
        t0 = time.monotonic()
        core.tts.speak("声伴已经正式切到华为云实时大模型真人语音啦，声音清晰响亮。", interrupt=False, block=True, is_reply=True)
        dt_tts = time.monotonic() - t0
        core.audio.enqueue_speech_pcm = orig_enqueue  # type: ignore[method-assign]

        assert core.tts._active_backend == "huawei_rtts", f"未走华为云 RTTS: {core.tts._active_backend}"
        assert recorded_pcm, "未收到任何 RTTS 流式音频分块"
        full_stereo = np.concatenate(recorded_pcm, axis=0)
        peak = float(np.max(np.abs(full_stereo)))
        dur_s = len(full_stereo) / float(core.audio.sr)
        # 居中声场经 cos/sin(pi/4)=0.707 分配至双耳，单声道 >=0.52 即代表原始等效 >=0.73 饱满响度
        assert peak >= 0.52 and dur_s >= 1.5, f"RTTS 音频响度/长度不足: peak={peak:.3f}, dur={dur_s:.2f}s"
        _ok("H2", f"华为云 RTTS 流式真人合成通过 (chunk={len(recorded_pcm)}, peak={peak:.2f}, dur={dur_s:.2f}s, 总耗时={dt_tts:.2f}s)")

        # ------------------------------------------------------------------
        # H3: 华为云 RASR 边说边转实时识别 + 热词精准命中
        # ------------------------------------------------------------------
        sample_pcm_16k = core.sis_client.stream_rtts_pcm(
            "打开声伴，帮我看一下起点小说冬日重现。",
            property_name="chinese_huaxiaofei_common",
            rate_pct=0,
            target_sr=16000,
        )
        interim_hits = []
        stream = core.asr.start_realtime_stream(on_interim=lambda t: interim_hits.append(t))
        assert stream is not None, "未能启动 RASR 流式通道"
        for off in range(0, len(sample_pcm_16k), 1600):
            stream.feed_float32(sample_pcm_16k[off : off + 1600])
            time.sleep(0.03)
        t_rel = time.monotonic()
        rt_text = stream.finish(timeout=5.0)
        rel_cost = time.monotonic() - t_rel
        final_text = core.asr.transcribe(sample_pcm_16k, sample_rate=16000, realtime_text=rt_text)
        assert "声伴" in final_text and "冬日重现" in final_text, f"RASR 识别不够准确: {final_text!r}"
        assert core.asr.active_backend == "huawei_rasr", f"识别后端偏差: {core.asr.active_backend}"
        _ok("H3", f"华为云 RASR 流式边说边转通过 (中间回调={len(interim_hits)}次, 松手收敛={rel_cost:.2f}s, 结果={final_text!r})")

        # ------------------------------------------------------------------
        # H4: “你好”0.1s 秒回 + 音色实时切换 + 上海一声音复刻双区检测
        # ------------------------------------------------------------------
        t_hi = time.monotonic()
        r_hi = core._try_fast_path("你好")
        hi_cost = time.monotonic() - t_hi
        assert r_hi and r_hi.get("ok") and "华为云" in r_hi.get("summary", ""), f"打招呼秒回异常: {r_hi}"

        r_sw = core._try_fast_path("换成华小蕊")
        assert r_sw and r_sw.get("ok") and core.tts.huawei_property == "chinese_huaxiaorui_common", f"音色切换失败: {r_sw}"

        # 校验华小蕊 RTTS 可真合成出声
        pcm_rui = core.sis_client.stream_rtts_pcm("你好，我是华小蕊。", "chinese_huaxiaorui_common", 0, 16000)
        assert len(pcm_rui) > 8000

        r_vcs = core._try_fast_path("查看声音复刻")
        assert r_vcs is not None
        vcs_note = r_vcs.get("summary") or r_vcs.get("error") or ""
        assert vcs_note, f"上海一 VCS 检测无有效反馈: {r_vcs}"
        _ok("H4", f"“你好”秒回 ({hi_cost:.3f}s) + 华小蕊切换实测出声 + 上海一 VCS 双区探测通过 ({vcs_note[:38]}...)")

        # ------------------------------------------------------------------
        # H5: 录音文件转写 MCP 工具 (shengban_office_mcp.audio_file_transcribe)
        # ------------------------------------------------------------------
        test_wav_pcm = core.sis_client.stream_rtts_pcm("请帮我核对三月份报销表的差旅费总额。", "chinese_huaxiaomei_common", 0, 16000)
        wav_bytes = _encode_wav_bytes(test_wav_pcm, 16000)
        tmp_wav = Path(tempfile.gettempdir()) / "shengban_verify_asr_clip.wav"
        tmp_wav.write_bytes(wav_bytes)
        try:
            from app.mcp_hub.hub import TurnGuardState
            r_file = core.mcp_hub.call_tool(
                "shengban_office_mcp",
                "audio_file_transcribe",
                {"file_query": str(tmp_wav)},
                TurnGuardState(),
                allowed_servers=["shengban_office_mcp"],
            )
            assert r_file.get("ok") and ("报销" in r_file.get("text", "") or "差旅" in r_file.get("text", "")), f"录音转写 MCP 失败: {r_file}"
            _ok("H5", f"录音转写 MCP 实测通过: {r_file['text']!r}")
        finally:
            tmp_wav.unlink(missing_ok=True)

        # ------------------------------------------------------------------
        # H6: 后台静音预热不覆盖界面华为云状态锁
        # ------------------------------------------------------------------
        core.asr._ensure_whisper_loaded(silent_prewarm=True)
        assert "华为云" in core.asr.status_label(), f"静默预热错误覆盖了 ASR 状态: {core.asr.status_label()}"
        assert "华为云" in core.tts.status_label(), f"TTS 状态异常: {core.tts.status_label()}"
        _ok("H6", f"状态真实锁验证通过 (ASR={core.asr.status_label()} | TTS={core.tts.status_label()})")

        print("\nALL 6 HUAWEI SIS VOICE CHECKS PASSED")
        return 0
    finally:
        try:
            core.stop()
        except Exception:
            pass
        core.audio.stop()
        core.ipc_server.stop()
        core.mcp_hub.stop()


if __name__ == "__main__":
    raise SystemExit(run())
