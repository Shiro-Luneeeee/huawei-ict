"""声伴主程序核心总控状态机（串联五大声震节点、语音收发、CodeArts CLI、命名管道与三大场景执行器）。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional

from app.actuators.companion_controller import CompanionController
from app.actuators.desktop_controller import DesktopController
from app.actuators.document_controller import DocumentController
from app.actuators.media_library_service import MediaLibraryService
from app.actuators.notification_comm_service import NotificationAndCommService
from app.actuators.ocr_engine import OCREngine
from app.actuators.office_controller import OfficeController
from app.actuators.privacy_help import PrivacyHelpCapturer
from app.actuators.steam_app_service import SteamAndAppService
from app.actuators.system_media_controller import SystemMediaController
from app.actuators.web_controller import WebController
from app.actuators.web_research_service import WebResearchService
from app.brain.codearts_cli import CodeArtsCLIClient, narrate_service_op
from app.brain.constrained_agent import ConstrainedAgent
from app.brain.fast_summarizer import FastSummarizer
from app.brain.skill_registry import SkillRegistry
from app.config import AppConfig
from app.events import EventBus, FeedbackNode, redact_sensitive_text, strip_emoji
from app.feedback.audio_engine import AudioEngine
from app.feedback.haptic_synth import HapticPattern
from app.feedback.huawei_sis_client import HuaweiSISClient
from app.feedback.voice_io import (
    MicRecorder,
    SpeechRecognizer,
    SpeechSynthesizer,
    _postprocess_asr_text,
    humanize_for_blind_speech,
)
from app.input.hotkey_listener import GlobalHotkeyListener, HotkeyCallbacks
from app.mcp_hub.hub import MCPHub, TurnGuardState
from app.mcp_servers._bridge import execute_service_op
from app.safety.confirm_gate import ConfirmGate
from app.safety.ipc_pipe import NamedPipeServer
from app.safety.snapshot_mgr import SnapshotManager

logger = logging.getLogger("shengban.core")

_REPLAY_PHRASES = (
    "再说一遍",
    "再念一遍",
    "没听清",
    "没听清楚",
    "重复一遍",
    "重复一下",
    "刚才说什么",
    "再讲一遍",
    "再播一遍",
    "重播",
)

_GREETING_PHRASES = (
    "你好", "您好", "在吗", "听得到", "听得见", "能听到吗",
    "测试麦克风", "测试语音", "语音测试", "你是谁", "声音怎么样",
)


class ShengbanCore:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.bus = EventBus()

        # 1. 音频、华为云语音交互客户端 (RASR/RTTS/VCS/热词表) 与拟真嗡嗡震动引擎
        self.sis_client = HuaweiSISClient(cfg)
        self.audio = AudioEngine(
            event_bus=self.bus,
            sample_rate=int(cfg.get("audio.output_sample_rate", 44100)),
            blocksize=int(cfg.get("audio.blocksize", 512)),
            speech_volume=float(cfg.get("audio.speech_volume", 0.96)),
            buzz_volume=float(cfg.get("audio.buzz_volume", 0.72)),
            wait_pulse_interval=float(cfg.get("audio.wait_pulse_interval_sec", 1.45)),
            watchdog_interval=float(cfg.get("audio.watchdog_interval_sec", 3.0)),
            output_device_query=str(cfg.get("audio.output_device", "")),
        )
        self.mic = MicRecorder(
            event_bus=self.bus,
            sample_rate=int(cfg.get("audio.input_sample_rate", 16000)),
        )
        self.asr = SpeechRecognizer(cfg, self.bus, sis_client=self.sis_client)
        self.tts = SpeechSynthesizer(cfg, self.audio, self.bus, sis_client=self.sis_client)

        # 2. 安全网关与状态快照
        self.confirm_gate = ConfirmGate(
            event_bus=self.bus,
            on_trigger_feedback=self._on_sensitive_feedback,
            timeout_sec=float(cfg.get("safety.confirm_timeout_sec", 45)),
        )
        self.snapshots = SnapshotManager(cfg.get("safety.snapshot_dir", "data/snapshots"), self.bus)

        # 3. 纯数据/系统协议主通道 + 原版桌面视觉与控件兜底服务（快路优先，该睁眼时立刻睁眼）
        self.ocr = OCREngine(cfg)
        self.office = OfficeController(cfg, self.confirm_gate, self.snapshots, progress_cb=self._on_stage_progress)
        self.web = WebController(cfg, self.bus, self.confirm_gate, self.snapshots, progress_cb=self._on_stage_progress)
        self.web_research = WebResearchService()
        self.desktop = DesktopController(
            cfg, self.bus, self.ocr, self.confirm_gate, self.snapshots, self.office, progress_cb=self._on_stage_progress
        )
        self.privacy = PrivacyHelpCapturer(cfg, self.ocr)
        self.sysmedia = SystemMediaController(cfg, self.bus, self.confirm_gate, progress_cb=self._on_stage_progress)
        self.desktop.sysmedia = self.sysmedia
        self.steam_app = SteamAndAppService(confirm_gate=self.confirm_gate)
        self.media_lib = MediaLibraryService(cfg)
        self.comm = NotificationAndCommService(cfg, confirm_gate=self.confirm_gate)
        self.docs = DocumentController(cfg, self.snapshots, progress_cb=self._on_stage_progress)
        self.companion = CompanionController(
            cfg, self.bus, on_proactive_alert=self._on_proactive_alert, web_ctrl=self.web
        )

        # 4. 声伴 v6.4：标准多源 MCPHub + 领域 SKILL.md + 热常驻大模型总结器 + 四步强约束大脑 + 零端口管道
        self.skills = SkillRegistry()
        self.mcp_hub = MCPHub(cfg, confirm_gate=self.confirm_gate, on_stage=self._on_stage_progress)
        self.cli = CodeArtsCLIClient(cfg, self.bus)
        self.summarizer = FastSummarizer(cfg, self.bus)
        self.constrained_agent = ConstrainedAgent(
            cfg, self.mcp_hub, self.skills, self.cli, summarizer=self.summarizer
        )
        self.ipc_server = NamedPipeServer(handler=self._handle_ipc_request)

        # 5. 运行状态与任务线程管理（含任务代数、动作小账本与盲操作熔断计数）
        self._task_lock = threading.Lock()
        self._busy = False
        self._task_cancel = threading.Event()
        self._task_gen: int = 0
        self._turn_tool_steps: int = 0
        self._turn_blind_ui_steps: int = 0
        self._action_journal: List[Dict[str, Any]] = []
        self.desktop.set_cancel_event(self._task_cancel)
        self._current_node = FeedbackNode.IDLE
        self._hud_toggle_cb = None
        self._last_stage_spoken_ts = 0.0
        self._last_stage_spoken_text = ""
        self._started = False
        self._untrusted_notice_spoken = False
        self._ptt_generation = 0
        self._active_asr_stream = None
        self._current_step_desc = ""
        self._last_action_context = ""

        # 6. 全局底层按键监听（默认方案 B：空格 0 延迟接管）
        self.hotkeys = GlobalHotkeyListener(
            callbacks=HotkeyCallbacks(
                on_ptt_start=self.on_ptt_start,
                on_ptt_end=self.on_ptt_end,
                on_interrupt=self.on_interrupt,
                on_undo_snapshot=self.on_undo_snapshot,
                on_confirm_accept=self.on_confirm_accept,
                on_toggle_pause=self.on_toggle_pause,
                on_segment_nav=self.on_segment_nav,
                on_rate_change=self.on_rate_change,
                on_privacy_help=self.on_privacy_help,
                on_toggle_hud=self.on_toggle_hud,
                is_confirm_pending=lambda: self.confirm_gate.is_pending,
                is_busy_or_speaking=lambda: self._busy or self.audio.is_speaking,
            ),
            mode=str(cfg.get("input.mode", "b")),
            long_press_ms=int(cfg.get("input.long_press_ms", 250)),
            double_esc_window_ms=int(cfg.get("input.double_esc_window_ms", 450)),
            enabled_on_start=bool(cfg.get("input.enabled_on_start", True)),
        )

    def register_hud_toggle(self, fn) -> None:
        self._hud_toggle_cb = fn

    def start(self, enable_hotkeys: bool = True, announce: bool = True) -> None:
        if self._started:
            return
        self._started = True
        self.audio.start()
        self.ipc_server.start()
        self.mcp_hub.start()
        self.web.start_bridge()
        self.desktop.start_popup_suppressor()
        self.sysmedia.start()
        self.companion.start()
        self.asr.warmup_async()
        self.bus.emit("engine_status", asr=self.asr.status_label(), tts=self.tts.status_label())
        # 启动唯一热常驻华为云大脑（全 5 组 MCP 常驻在线，不再额外起第二个重复守护进程）
        self.cli.start_daemon_async()
        if enable_hotkeys:
            self.hotkeys.start()

        self.bus.emit(
            "system_ready",
            cli_status=self.cli.status_label(),
            input_mode=self.hotkeys.mode.upper(),
            listening=self.hotkeys.enabled,
            audio_device=self.audio.active_device_name,
            snapshots=self.snapshots.count(),
        )
        if announce:
            self.audio.play_haptic(HapticPattern.SUCCESS_CRISP, pan=0.0)
            greeting = "声伴准备好啦，按住空格直接跟我说话就行。"
            self.tts.speak_async(greeting, pan=0.0)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._task_cancel.set()
        if self._active_asr_stream is not None:
            try:
                self._active_asr_stream.abort()
            except Exception:
                pass
            self._active_asr_stream = None
        self.cli.interrupt()
        self.cli.stop_daemon()
        self.summarizer.stop()
        self.tts.stop()
        self.hotkeys.stop()
        self.companion.stop()
        self.sysmedia.stop()
        self.desktop.stop_popup_suppressor()
        self.desktop.restore_all_scaled_windows()
        self.web.stop_bridge()
        self.mcp_hub.stop()
        self.ipc_server.stop()
        self.audio.stop()
        self.asr.unload()

    def _set_node(self, node: FeedbackNode, label: str, detail: str = "") -> None:
        self._current_node = node
        self.bus.emit("node_change", node=node.value, label=label, detail=detail)

    # ------------------------------------------------------------------
    # 五节点反馈核心回调
    # ------------------------------------------------------------------
    def _on_sensitive_feedback(self, summary: str, pan: float) -> None:
        """节点 04：暂停呼吸慢震 -> 播放有力双震 -> 自然平和地确认敏感操作。"""
        self.audio.stop_wait_pulse()
        self.tts.flush_and_stop()
        self.audio.play_haptic(HapticPattern.SENSITIVE_DOUBLE, pan=pan)
        time.sleep(0.42)
        prompt = f"注意一下哦，{summary}。确认的话按一下回车，不想执行按退出键就行。"
        self.tts.speak(prompt, pan=pan, interrupt=False, block=False)

    def _on_stage_progress(self, stage_text: str) -> None:
        """节点 02：实时更新内部进度文本 + 推送 HUD + 给 CLI 看门狗续命。"""
        self.cli.touch_heartbeat()
        clean = redact_sensitive_text(strip_emoji(stage_text)).strip()
        if not clean or self._task_cancel.is_set() or self.confirm_gate.is_pending:
            return
        self._current_step_desc = clean
        self._set_node(FeedbackNode.NODE_02_WAITING, "处理中", clean)
        self.bus.emit("cli_stream", line=clean)

    def _on_step_speech(self, brief_text: str) -> None:
        """真实小步进展大白话汇报：加入独立语音队列自然排队，绝不打断前半句、绝不念专业术语、绝不重复刷屏。"""
        clean = humanize_for_blind_speech(redact_sensitive_text(strip_emoji(brief_text))).strip()
        if not clean or self._task_cancel.is_set() or self.confirm_gate.is_pending:
            return
        now = time.monotonic()
        if clean == self._last_stage_spoken_text and (now - self._last_stage_spoken_ts) < 6.0:
            return
        if (now - self._last_stage_spoken_ts) < 1.35:
            return
        self._last_stage_spoken_ts = now
        self._last_stage_spoken_text = clean
        self._current_step_desc = clean
        self.tts.speak_async(clean, pan=0.0, interrupt=False, is_reply=False)

    def _on_proactive_alert(self, message: str) -> None:
        """主动副驾提醒回调（定时提醒到点 / 听觉雷达盯到下载完成或网页关键词出现）。"""
        clean = strip_emoji(message).strip()
        if not clean:
            return
        self.bus.emit("cli_stream", line=f"主动提醒：{clean}")
        self._set_node(FeedbackNode.NODE_05_VERIFY, "贴心提醒", clean)
        self.audio.play_haptic(HapticPattern.RECEIVED_CHIME, pan=0.0)
        self.tts.speak_async(clean, pan=0.0, interrupt=False, is_reply=True)

    # ------------------------------------------------------------------
    # 按键交互入口（测试版替代实体交互棒）
    # ------------------------------------------------------------------
    def on_ptt_start(self) -> None:
        """节点 01（按下）：让出耳朵收音，同时启动华为云 RASR 边说边转流式识别。"""
        self._ptt_generation += 1
        if self.audio.is_speaking or self._tts_has_pending():
            self.tts.flush_and_stop()
        if self._active_asr_stream is not None:
            try:
                self._active_asr_stream.abort()
            except Exception:
                pass
            self._active_asr_stream = None

        self._set_node(FeedbackNode.NODE_01_LISTEN, "收声即回响", "正在聆听，松开空格立即发送")
        self.audio.play_haptic(HapticPattern.START_LISTEN, pan=0.0)
        stream = None
        try:
            stream = self.asr.start_realtime_stream(
                on_interim=lambda txt: self.bus.emit("interim_transcript", text=txt)
            )
        except Exception:
            stream = None
        self._active_asr_stream = stream
        ok = self.mic.start(on_chunk=stream.feed_float32 if stream is not None else None)
        if not ok:
            if stream is not None:
                stream.abort()
                self._active_asr_stream = None
            self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
            self.tts.speak_async("哎呀，电脑这边没连上话筒，你看看耳机或者麦克风插稳了没有。", interrupt=True)
            self._set_node(FeedbackNode.IDLE, "待机中", "麦克风没连上")

    def _tts_has_pending(self) -> bool:
        try:
            return not self.tts._tts_queue.empty()
        except Exception:
            return False

    def on_ptt_end(self) -> None:
        """节点 01（松手）：立即响起柔和轻提示音确认已收到，毫秒收尾流式识别结果并执行。"""
        if not self.mic.is_recording:
            return
        stream = self._active_asr_stream
        self._active_asr_stream = None
        audio_data, duration = self.mic.stop()
        self.audio.play_haptic(HapticPattern.RECEIVED_CHIME, pan=0.0)

        if duration < 0.22:
            if stream is not None:
                stream.abort()
            self._set_node(FeedbackNode.IDLE, "待机中", "按键过短")
            return

        ptt_gen = self._ptt_generation
        self._set_node(FeedbackNode.NODE_02_WAITING, "识别与推进", f"已收到 {duration:.1f} 秒语音，正在听写")
        threading.Thread(
            target=self._process_recorded_audio,
            args=(audio_data, ptt_gen, stream),
            name="shengban-voice-task",
            daemon=True,
        ).start()

    def _process_recorded_audio(self, audio_data, ptt_gen: int, realtime_stream=None) -> None:
        if ptt_gen != self._ptt_generation:
            if realtime_stream is not None:
                realtime_stream.abort()
            return
        if not self._busy:
            self.audio.start_wait_pulse()
        realtime_text = ""
        if realtime_stream is not None:
            try:
                realtime_text = realtime_stream.finish(timeout=3.8)
            except Exception:
                realtime_text = ""
        try:
            text = self.asr.transcribe(audio_data, sample_rate=self.mic.sr, realtime_text=realtime_text)
        except Exception as exc:
            logger.error("语音识别异常: %s", exc)
            text = ""

        # 若听写期间用户又按下空格或按 Esc 打断，直接作废旧录音
        if ptt_gen != self._ptt_generation:
            return

        if not text:
            if not self._busy:
                self.audio.stop_wait_pulse()
            self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
            self._set_node(FeedbackNode.IDLE, "待机中", "没太听清")
            self.tts.speak_async("刚才这句声音太轻我没太听清，麻烦按住空格再跟我说一遍哈。", interrupt=False)
            return

        safe_text = redact_sensitive_text(text)
        self.bus.emit("transcript", text=safe_text)

        # 若当前正处于敏感双震等待确认态，用户也支持直接语音说“确认/取消”
        if self.confirm_gate.is_pending:
            self.audio.stop_wait_pulse()
            if any(k in text for k in ("确认", "放行", "同意", "好的", "执行", "写吧")):
                self.on_confirm_accept()
            else:
                self.on_interrupt()
            return

        # 关键解耦：如果后台正在干活，先看用户是不是在“问进度/纯粹喊停”——问进度不断活、纠错或换指令毫秒急停！
        if self._busy:
            if self._handle_while_busy(text):
                return
            self._abort_current_work(silent=True)
            # 最多等 0.65s 让被急停的旧鼠标/工具线程彻底收手，绝不跟新指令抢鼠标
            wait_end = time.monotonic() + 0.65
            while self._busy and time.monotonic() < wait_end:
                time.sleep(0.04)

        self.submit_text_command(text)

    def _handle_while_busy(self, clean_text: str) -> bool:
        """后台任务进行中用户按空格说话的智能分流：问进度不断活、纯粹喊停立刻停手、纠错或换指令立即急停切新回合。"""
        c = clean_text.strip("。！？!? ")
        progress_queries = (
            "好了吗", "做好了吗", "做好没", "弄好没", "搞定没", "完成了吗",
            "什么情况", "啥情况", "到哪", "怎么样", "咋样", "在干嘛",
            "在干什么", "还在吗", "还要多久", "卡住了吗", "到哪一步", "进度", "有结果吗",
        )
        if len(c) <= 22 and any(p in c for p in progress_queries) and not any(k in c for k in ("错", "不对", "不是", "别", "停", "算了")):
            step = humanize_for_blind_speech(self._current_step_desc) or "正在帮你看界面"
            self.tts.speak_async(f"还在帮你弄呢，现在{step}，稍微等两秒就好啦。", pan=0.0, interrupt=False)
            return True

        # 纯粹喊停（不带新任务动词）直接立刻停手
        stop_cmds = ("停", "停下", "停止", "算了", "取消", "别弄了", "别搞了", "不用了", "别点了", "别滚了", "不要这样了")
        has_new_goal = bool(re.search(r"(?:打开|播放|放|播|看看|查|搜|问|写|帮我|切换|换)", c))
        if len(c) <= 14 and any(c == s or s in c for s in stop_cmds) and not has_new_goal:
            self._abort_current_work(silent=False)
            self.tts.speak_async("好嘞，我已经立刻停手了，不会再乱点。", pan=0.0, interrupt=True)
            return True

        return False

    @staticmethod
    def _is_replay_request(clean: str) -> bool:
        return len(clean) <= 14 and any(p in clean for p in _REPLAY_PHRASES)

    @staticmethod
    def _is_short_greeting(clean: str) -> bool:
        return len(clean) <= 10 and any(p in clean for p in _GREETING_PHRASES)

    def _try_fast_path(self, clean: str) -> Optional[Dict[str, Any]]:
        """极速常用短口令车道（仍 100% 通过常驻 MCPHub 标准协议执行，毫秒级直达绝不绕路）。"""
        if len(clean) > 22:
            return None
        c = clean.strip("。！？!? ")
        fast_guard = TurnGuardState(max_failures_per_tool=2)

        def _fast_mcp(server: str, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
            return self.mcp_hub.call_tool(
                server_name=server,
                tool_name=tool,
                arguments=args,
                turn_state=fast_guard,
                allowed_servers=[server],
            )

        # 0. 日常打招呼 / 试音 / 音色秒切（秒回绝不冷启 CLI）
        if self._is_short_greeting(c):
            return _fast_mcp("shengban_comm_mcp", "voice_manage", {"action": "greeting"})
        if any(k in c for k in ("什么语音", "什么声音", "语音状态")):
            return _fast_mcp("shengban_comm_mcp", "voice_manage", {"action": "status"})
        if any(k in c for k in ("换声音", "换音色", "换成华", "换男声", "换女声", "声音复刻")):
            act = "vcs_list" if "复刻" in c else "switch"
            return _fast_mcp("shengban_comm_mcp", "voice_manage", {"action": act, "target": c})

        # 1. 全域影音秒控与系统音量
        if any(k in c for k in ("下一首", "切歌", "换一首歌", "换首歌")):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "next"})
        if any(k in c for k in ("上一首", "前一首")):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "prev"})
        if (
            c in ("暂停", "暂停播放", "暂停音乐", "先停一下", "别放了", "给我停掉", "停掉", "把歌停了")
            or re.search(r"(?:怎么在|别|不要|先)?放歌.*?(?:停|关)", c)
            or re.search(r"(?:歌|音乐|播放).*?(?:停掉|暂停|关掉)", c)
        ):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "pause"})
        if c in ("继续播放", "继续放", "恢复播放"):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "play"})
        if (
            any(k in c for k in ("现在放的什么歌", "放的是什么歌", "正在放什么", "当前曲目", "这首歌叫什么", "播放的是什么"))
            or re.search(r"(?:现在|正在|当前).*(?:播放|放).*(?:什么|哪首)", c)
        ):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "status"})
        m_vol = re.search(r"(?:音量|声音).*?(?:调到|设成|设为|开到)\s*(\d{1,3})", c)
        if m_vol:
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "set_volume", "volume_pct": int(m_vol.group(1))})
        if any(k in c for k in ("声音大一点", "音量大一点", "调大音量", "声音大点", "音量加")):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "volume_up"})
        if any(k in c for k in ("声音小一点", "音量小一点", "调小音量", "声音小点", "音量减")):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "volume_down"})
        if c in ("静音", "取消静音", "关声音"):
            return _fast_mcp("shengban_media_mcp", "media_transport_control", {"action": "mute"})

        # 2. 电脑管家秒查（时间/电量/网络/清屏）
        if any(k in c for k in ("现在几点", "几点了", "今天几号", "今天星期几")):
            return _fast_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "time"})
        if any(k in c for k in ("还有多少电", "电量多少", "电还剩多少", "在充电吗")):
            return _fast_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "battery"})
        if any(k in c for k in ("连上网了吗", "有网吗", "断网了吗", "连着什么wifi", "网络正常吗")):
            return _fast_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "network"})
        if c in ("返回桌面", "回到桌面", "清屏", "清理桌面", "收起所有窗口", "全部清掉"):
            return _fast_mcp("shengban_desktop_mcp", "desktop_clear_screen", {})

        # 3. 剪贴板、备忘提醒与正文续读秒查
        if any(k in c for k in ("接着念", "继续念", "继续往下念", "往下念", "念后面的", "念剩下的")):
            return _fast_mcp("shengban_desktop_mcp", "screen_continue_reading", {})
        if any(k in c for k in ("剪贴板里有什么", "刚才复制了什么", "查一下剪贴板")):
            return _fast_mcp("shengban_comm_mcp", "clipboard_and_reminder", {"domain": "clipboard", "action": "list"})
        if any(k in c for k in ("我有哪些提醒", "今天有什么待办", "查一下备忘录", "有哪些备忘")):
            return _fast_mcp("shengban_comm_mcp", "clipboard_and_reminder", {"domain": "reminder", "action": "list"})

        return None

    def _format_action_journal(self) -> str:
        """把最近真实执行过的动作和系统当前播放状态整理成简洁大白话账本，供纠错时避免失忆。"""
        lines: List[str] = []
        for rec in self._action_journal[-5:]:
            op = rec.get("op", "")
            ok_tag = "成功" if rec.get("ok") else "没成"
            detail = rec.get("detail", "")
            lines.append(f"- 动作[{op}]({ok_tag})：{detail}")
        try:
            sm = self.sysmedia.media_control("status")
            if sm.get("playing") and sm.get("title"):
                lines.append(f"- 当前系统正在播放的真实曲目：《{sm.get('title')}》（歌手：{sm.get('artist') or '未知'}）")
        except Exception:
            pass
        return "\n".join(lines) if lines else "暂无上一步执行记录。"

    def _build_instant_ack(self, clean: str) -> Tuple[str, str]:
        """绝不播报预置敷衍开场白；区分“放弃旧任务切新任务”与“纠错复盘（三段大白话）”，并携带现场动作账本防失忆。"""
        is_abandon_and_switch = bool(
            re.search(r"(?:算了|别这样|不要这样|别弄了|别滚了|先别|不用了)", clean)
            and re.search(r"(?:打开|播放|放|播|看看|查|搜|问|写|换)", clean)
        )
        if is_abandon_and_switch:
            brain_input = (
                f"【用户放弃旧任务并改派新任务】用户原话：{clean}\n"
                f"请立刻彻底放弃之前所有未完成的操作（绝不要再回头滚或点旧歌单/旧窗口！），"
                f"先用极短一句大白话答应（如“好，不折腾刚才那个了”），然后直接按四级顺位（协议/搜索直达优先）落实这个新任务。"
            )
            return "", brain_input

        is_correction = any(
            k in clean
            for k in (
                "不对", "错了", "不是这首", "放错了", "播错了", "不是浏览器", "不是网页",
                "我说的是", "怎么会是", "听错了", "点错了", "看错了", "不是这", "不是那个",
                "胡说", "都没有打开", "没干好", "为什么你不用", "为什么用",
            )
        )
        if is_correction:
            journal = self._format_action_journal()
            brain_input = (
                f"【用户纠错与复盘提醒】用户指出刚才没干好（原话：{clean}）。\n"
                f"【上一轮真实动作小账本（供如实复盘，嘴上禁用任何英文工具名和技术黑话）】\n{journal}\n\n"
                f"请严格按普通人听得懂的温暖大白话回应：\n"
                f"1. 第一句坦诚承认刚才哪里没干好（点错了哪首或漏了哪步）；\n"
                f"2. 用日常大白话讲清为什么会出错；\n"
                f"3. 讲清楚接下来打算换什么更稳的办法改（严禁重复刚才失败的手滚老路！如果用户明确要求放对的歌或重看画面，直接调用四级顺位里更稳的整套工具去落实；如果只是质问原因，先讲透原因和下一步建议征求对方同意）。"
            )
            return "", brain_input
        return "", clean

    def submit_text_command(self, text: str) -> None:
        """主任务执行入口：同音/尾音纠偏 -> 瞬时重播 -> 0.1s 直通车道 -> 连招宏展开 -> 语音与操作双线并行不截断。"""
        clean = _postprocess_asr_text(strip_emoji(text).strip())
        if not clean:
            return

        safe_clean = redact_sensitive_text(clean)
        self.bus.emit("transcript", text=safe_clean)

        # 0. 语音“再说一遍 / 没听清”瞬时重播上一条实质性回答（<0.05s，不重跑工具或大模型）
        if self._is_replay_request(clean):
            self.audio.stop_wait_pulse()
            seg = self.audio.replay_last_reply()
            if seg is not None:
                self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=seg.pan)
                self._set_node(FeedbackNode.NODE_05_VERIFY, "重播上一条", seg.text)
            else:
                self.tts.speak_async("我刚才还没给你讲过话呢，你按住空格直接问我就行。", interrupt=True)
                self._set_node(FeedbackNode.IDLE, "待机中", "暂无可重播内容")
            return

        # 0.2 0.1 秒本机极速直通车道（切歌/停歌/查歌/音量/时间/电量/网络/清屏等秒回）
        fast_res = self._try_fast_path(clean)
        if fast_res is not None:
            self.audio.stop_wait_pulse()
            reply = strip_emoji(str(fast_res.get("summary") or fast_res.get("reply") or "办好了。"))
            self._set_node(FeedbackNode.NODE_05_VERIFY, "极速完成", reply)
            self.audio.play_haptic(HapticPattern.SUCCESS_CRISP, pan=0.0)
            self.tts.speak(reply, pan=0.0, interrupt=False, is_reply=True)
            return

        # 0.3 检查是否命中用户自己教的“专属连招”宏
        macro_hit = self.companion.match_macro(clean)
        if macro_hit is not None:
            m_name, m_inst = macro_hit
            clean = f"用户触发了专属连招“{m_name}”，请按顺序把以下步骤全部落实并汇报结果：{m_inst}"

        with self._task_lock:
            self._task_gen += 1
            my_task_gen = self._task_gen
            self._busy = True
            self._task_cancel.clear()
            self._turn_tool_steps = 0
            self._turn_blind_ui_steps = 0
            self._last_stage_spoken_ts = 0.0
            self._last_stage_spoken_text = ""
            self._current_step_desc = "正在接手处理"

        self._set_node(FeedbackNode.NODE_02_WAITING, "工作中", safe_clean)
        self.audio.start_wait_pulse()

        # 第一拍：先用 1 句自然人话总结意图，追问场景直接开口问，音画/播报双线排队绝不腰斩
        instant_ack, brain_input = self._build_instant_ack(clean)
        if instant_ack:
            self.tts.speak_async(instant_ack, pan=0.0, interrupt=False)

        self._last_action_context = safe_clean[:36]

        try:
            result = self._dispatch_brain(brain_input, raw_clean=clean)

            if self._task_cancel.is_set() or my_task_gen != self._task_gen or result.get("cancelled"):
                self._set_node(FeedbackNode.NODE_03_INTERRUPT, "已打断取消", result.get("error", "操作已取消"))
                if result.get("cancelled") and result.get("error") and not self._task_cancel.is_set() and my_task_gen == self._task_gen:
                    self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
                    self.tts.speak(result["error"], interrupt=False)
                return

            # 第三拍：全出口人话净水过滤后排队念出完整回答（interrupt=False，绝不吞掉半句话！）
            if result.get("ok"):
                raw_reply = str(result.get("reply") or result.get("summary") or "已经帮你办好啦。")
                reply = humanize_for_blind_speech(raw_reply) or "已经帮你办好啦。"
                x_ratio = result.get("x_ratio")
                pan = self.tts.x_ratio_to_pan(x_ratio) if x_ratio is not None else 0.0
                self.audio.stop_wait_pulse()
                self._set_node(FeedbackNode.NODE_05_VERIFY, "已完成", reply)
                self.audio.play_haptic(HapticPattern.SUCCESS_CRISP, pan=pan)
                self.tts.speak(reply, pan=pan, interrupt=False, is_reply=True)
            else:
                raw_err = str(result.get("error") or "刚刚没能办成，你可以换个说法或者再让我试一次。")
                err = humanize_for_blind_speech(raw_err) or "刚刚这一步没成，要不你跟我说清下一步你想怎么弄，我马上配合你。"
                self.audio.stop_wait_pulse()
                self._set_node(FeedbackNode.NODE_05_VERIFY, "异常提示", err)
                self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
                self.tts.speak(err, pan=0.0, interrupt=False, is_reply=True)
        except Exception as exc:
            logger.exception("任务执行未捕获异常")
            self.audio.stop_wait_pulse()
            self._set_node(FeedbackNode.NODE_05_VERIFY, "异常提示", str(exc))
            self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
            self.tts.speak("刚刚处理这一步的时候出了点小岔子，没办成，麻烦你再跟我说一遍我重来。", interrupt=False)
        finally:
            self.audio.stop_wait_pulse()
            self._current_step_desc = ""
            with self._task_lock:
                if my_task_gen == self._task_gen:
                    self._busy = False

    def _dispatch_brain(self, user_text: str, raw_clean: str = "") -> Dict[str, Any]:
        """声伴 v6.0 唯一调度入口：四步强约束状态机 (Skill + 100% MCPHub 协议调度)。"""
        return self.constrained_agent.execute(
            user_text=user_text,
            raw_clean=raw_clean or user_text,
            on_stage=self._on_stage_progress,
            on_stream_log=lambda line: self.bus.emit("cli_stream", line=line),
            on_step_speech=self._on_step_speech,
            is_cancelled=lambda: self._task_cancel.is_set(),
        )

    def _abort_current_work(self, silent: bool = False) -> None:
        self._ptt_generation += 1
        with self._task_lock:
            self._task_gen += 1
        self._task_cancel.set()
        if self._active_asr_stream is not None:
            try:
                self._active_asr_stream.abort()
            except Exception:
                pass
            self._active_asr_stream = None
        self.audio.stop_wait_pulse()
        self.tts.flush_and_stop()
        if self.confirm_gate.is_pending:
            self.confirm_gate.resolve(False)
        self.summarizer.interrupt()
        self.cli.interrupt()
        if not silent:
            self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
            self._set_node(FeedbackNode.NODE_03_INTERRUPT, "随叫随停", "已立即停止当前播报与任务")

    def on_interrupt(self) -> None:
        """节点 03（按下 Esc）：毫秒级打断语音、中止 CLI 或拒绝敏感操作。"""
        was_confirm = self.confirm_gate.is_pending
        self._abort_current_work(silent=False)
        if was_confirm:
            self.tts.speak_async("好嘞，那就先不弄啦，已经给你取消了。", interrupt=True)

    def on_confirm_accept(self) -> None:
        """节点 04（按下 Enter）：放行当前挂起的敏感动作。"""
        if self.confirm_gate.is_pending:
            self.tts.flush_and_stop()
            self.audio.play_haptic(HapticPattern.RECEIVED_CHIME, pan=0.0)
            self.audio.start_wait_pulse()
            self.confirm_gate.resolve(True)

    def on_undo_snapshot(self) -> None:
        """双击 Esc：回滚最近一条文件/网页/窗口状态快照并核验播报。"""
        ok, msg = self.snapshots.undo_last()
        if ok:
            self._set_node(FeedbackNode.NODE_05_VERIFY, "快照已撤回", msg)
            self.audio.play_haptic(HapticPattern.SUCCESS_CRISP, pan=0.0)
        else:
            self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
        self.tts.speak_async(msg, interrupt=True)

    def on_toggle_pause(self, enabled: bool) -> None:
        self.bus.emit("listening_state", enabled=enabled)
        self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
        msg = "好嘞，我又开始听你按空格说话啦。" if enabled else "行，我先歇着不抢空格键了，你正常打字就行。"
        self.tts.speak_async(msg, interrupt=True)

    def on_segment_nav(self, delta: int) -> None:
        seg = self.audio.replay_segment(delta)
        if seg:
            self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=seg.pan)
        else:
            self.tts.speak_async("前头还没有播报过的记录呢。", interrupt=True)

    def on_rate_change(self, delta: int) -> None:
        new_rate = self.tts.adjust_rate(delta)
        self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
        self.tts.speak_async(f"现在的语速调到百分之 {100 + new_rate} 啦。", interrupt=True)

    def on_privacy_help(self) -> None:
        threading.Thread(
            target=lambda: self.submit_text_command("隐私打码脱敏截图求助"),
            daemon=True,
        ).start()

    def on_toggle_hud(self) -> None:
        if self._hud_toggle_cb:
            self._hud_toggle_cb()

    # ------------------------------------------------------------------
    # 零端口命名管道处理（仅供 MCP Server 子进程回连共享 ConfirmGate/快照/活动服务，严禁加锁或反向调 MCPHub）
    # ------------------------------------------------------------------
    def _mcp_services_dict(self) -> Dict[str, Any]:
        return {
            "office": self.office,
            "docs": self.docs,
            "sysmedia": self.sysmedia,
            "steam_app": self.steam_app,
            "media_lib": self.media_lib,
            "comm": self.comm,
            "web": self.web,
            "web_research": self.web_research,
            "desktop": self.desktop,
            "companion": self.companion,
            "privacy": self.privacy,
            "snapshots": self.snapshots,
            "sis": self.sis_client,
            "voice_tts": self.tts,
            "voice_asr": self.asr,
            "step_speech": self._on_step_speech,
        }

    def _handle_ipc_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = req.get("op")
        if op == "mcp_service":
            service_op = str(req.get("service_op", ""))
            args = dict(req.get("args") or {})
            self.cli.touch_heartbeat()

            # 急停护盾：一旦用户已按空格打断或按 Esc，任何后台残留延迟发来的 MCP 请求直接秒拒，绝不抢鼠标！
            if self._task_cancel.is_set():
                logger.info("已拦截打断后的残留管道请求 [%s]", service_op)
                return {"ok": False, "cancelled": True, "error": "用户刚刚已经打断了当前任务，请立刻停止所有操作。"}

            # 盲操作硬熔断护栏：杜绝 AI 在第 4 顺位连续盲滚/盲点超过 3 次或单轮超 8 步变犟驴！
            if self._busy:
                self._turn_tool_steps += 1
                if service_op in ("desktop.scroll", "desktop.click_element", "desktop.inspect_ui"):
                    self._turn_blind_ui_steps += 1
                    if self._turn_blind_ui_steps > 3:
                        logger.warning("触发第4顺位盲操作硬熔断 [%s] (已达 %d 次)", service_op, self._turn_blind_ui_steps)
                        return {
                            "ok": False,
                            "circuit_open": True,
                            "error": "连续尝试多次手动界面滚动/点击仍未完成，系统已强制刹车停手。请立即停止操作，用通俗大白话向用户说明没干好的原因和更稳的下一步方案。",
                        }
                if self._turn_tool_steps > 8:
                    logger.warning("触发单轮总步数硬熔断 [%s] (已达 %d 步)", service_op, self._turn_tool_steps)
                    return {
                        "ok": False,
                        "circuit_open": True,
                        "error": "这一轮已经连续执行太多步仍未收尾，系统已主动停手。请立刻用通俗大白话告诉用户当前卡在哪一步以及下一步建议。",
                    }

            safe_args = {
                k: ("***" if (k in ("text", "message_text") and "密码" in self._last_action_context) else v)
                for k, v in args.items()
            }
            logger.info("MCP 服务执行 [%s] args=%s", service_op, redact_sensitive_text(str(safe_args)))
            self.bus.emit("cli_stream", line=f"执行功能 {service_op}")
            if self._busy:
                step_spoken = narrate_service_op(service_op, args)
                if step_spoken:
                    self._on_stage_progress(step_spoken)
                    self._on_step_speech(step_spoken)
            res = execute_service_op(self._mcp_services_dict(), service_op, args)
            # 记入真实动作小账本（供纠错轮次如实复盘，永不失忆）
            try:
                detail = str(res.get("summary") or res.get("error") or res.get("title") or "")[:120]
                self._action_journal.append({"op": service_op, "ok": bool(res.get("ok")), "detail": detail})
                if len(self._action_journal) > 12:
                    self._action_journal = self._action_journal[-12:]
            except Exception:
                pass
            return res
        if op == "progress":
            self._on_stage_progress(str(req.get("text", "")))
            return {"ok": True}
        return {"ok": False, "error": f"未知管道操作: {op}"}

    # ------------------------------------------------------------------
    # 供演示监控条使用的试听与诊断快捷动作
    # ------------------------------------------------------------------
    def demo_haptic_showcase(self) -> None:
        """依次试听全部 6 种拟真线性马达嗡嗡声 + 双耳立体声方位演示。"""
        def _run():
            steps = [
                (FeedbackNode.NODE_01_LISTEN, HapticPattern.START_LISTEN, 0.0, "第一项，按下收声轻震。"),
                (FeedbackNode.NODE_01_LISTEN, HapticPattern.RECEIVED_CHIME, 0.0, "第二项，松手柔和确认音。"),
                (FeedbackNode.NODE_02_WAITING, HapticPattern.WAIT_SLOW_PULSE, 0.0, "第三项，等待时的呼吸慢震。"),
                (FeedbackNode.NODE_03_INTERRUPT, HapticPattern.INTERRUPT_SHORT, -0.62, "第四项，偏左耳的短震打断回应。"),
                (FeedbackNode.NODE_04_CONFIRM, HapticPattern.SENSITIVE_DOUBLE, 0.0, "第五项，敏感操作有力双震拦截。"),
                (FeedbackNode.NODE_05_VERIFY, HapticPattern.SUCCESS_CRISP, 0.62, "第六项，偏右耳的核验成功清脆单震。"),
                (FeedbackNode.NODE_05_VERIFY, HapticPattern.ERROR_LONG, 0.0, "最后一项，异常报错明显长震。"),
            ]
            for node, pat, pan, desc in steps:
                self._set_node(node, "声震试听", desc)
                self.audio.play_haptic(pat, pan=pan)
                time.sleep(0.55)
                self.tts.speak(desc, pan=pan, interrupt=False, block=True)
                time.sleep(0.25)
            self._set_node(FeedbackNode.IDLE, "待机中", "声震试听完成")

        threading.Thread(target=_run, daemon=True).start()
