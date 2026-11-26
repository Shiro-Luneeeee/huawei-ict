"""声伴主程序核心总控状态机（串联五大声震节点、语音收发、CodeArts CLI、命名管道与三大场景执行器）。"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from app.actuators.desktop_controller import DesktopController
from app.actuators.ocr_engine import OCREngine
from app.actuators.office_controller import OfficeController
from app.actuators.privacy_help import PrivacyHelpCapturer
from app.actuators.web_controller import WebController
from app.brain.codearts_cli import CodeArtsCLIClient
from app.brain.local_router import LocalFallbackRouter
from app.config import AppConfig
from app.events import EventBus, FeedbackNode, strip_emoji
from app.feedback.audio_engine import AudioEngine
from app.feedback.haptic_synth import HapticPattern
from app.feedback.voice_io import MicRecorder, SpeechRecognizer, SpeechSynthesizer
from app.input.hotkey_listener import GlobalHotkeyListener, HotkeyCallbacks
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

_GREETING_PHRASES = ("你好", "您好", "在吗", "听得到", "听得见", "测试麦克风")


class ShengbanCore:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.bus = EventBus()

        # 1. 音频与拟真嗡嗡震动引擎
        self.audio = AudioEngine(
            event_bus=self.bus,
            sample_rate=int(cfg.get("audio.output_sample_rate", 44100)),
            blocksize=int(cfg.get("audio.blocksize", 512)),
            speech_volume=float(cfg.get("audio.speech_volume", 0.92)),
            buzz_volume=float(cfg.get("audio.buzz_volume", 0.72)),
            wait_pulse_interval=float(cfg.get("audio.wait_pulse_interval_sec", 1.45)),
            watchdog_interval=float(cfg.get("audio.watchdog_interval_sec", 3.0)),
        )
        self.mic = MicRecorder(
            event_bus=self.bus,
            sample_rate=int(cfg.get("audio.input_sample_rate", 16000)),
        )
        self.asr = SpeechRecognizer(cfg, self.bus)
        self.tts = SpeechSynthesizer(cfg, self.audio, self.bus)

        # 2. 安全网关与状态快照
        self.confirm_gate = ConfirmGate(
            event_bus=self.bus,
            on_trigger_feedback=self._on_sensitive_feedback,
            timeout_sec=float(cfg.get("safety.confirm_timeout_sec", 45)),
        )
        self.snapshots = SnapshotManager(cfg.get("safety.snapshot_dir", "data/snapshots"), self.bus)

        # 3. 视觉 OCR 与三大核心场景执行器
        self.ocr = OCREngine(cfg)
        self.office = OfficeController(cfg, self.confirm_gate, self.snapshots, progress_cb=self._on_stage_progress)
        self.web = WebController(cfg, self.bus, self.confirm_gate, self.snapshots, progress_cb=self._on_stage_progress)
        self.desktop = DesktopController(
            cfg, self.bus, self.ocr, self.confirm_gate, self.snapshots, self.office, progress_cb=self._on_stage_progress
        )
        self.privacy = PrivacyHelpCapturer(cfg, self.ocr)

        # 4. 智能大脑：直调 CodeArts CLI + 本地零配置直连引擎 + 零端口命名管道 IPC
        self.cli = CodeArtsCLIClient(cfg, self.bus)
        self.local_router = LocalFallbackRouter(tool_executor=self.execute_tool)
        self.ipc_server = NamedPipeServer(handler=self._handle_ipc_request)

        # 5. 运行状态与任务线程管理
        self._task_lock = threading.Lock()
        self._busy = False
        self._task_cancel = threading.Event()
        self._current_node = FeedbackNode.IDLE
        self._hud_toggle_cb = None
        self._last_stage_spoken_ts = 0.0
        self._started = False
        self._untrusted_notice_spoken = False
        self._ptt_generation = 0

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
        self.web.start_bridge()
        self.desktop.start_popup_suppressor()
        self.asr.warmup_async()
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
        self.cli.interrupt()
        self.hotkeys.stop()
        self.desktop.stop_popup_suppressor()
        self.desktop.restore_all_scaled_windows()
        self.web.stop_bridge()
        self.ipc_server.stop()
        self.audio.stop()

    def _set_node(self, node: FeedbackNode, label: str, detail: str = "") -> None:
        self._current_node = node
        self.bus.emit("node_change", node=node.value, label=label, detail=detail)

    # ------------------------------------------------------------------
    # 五节点反馈核心回调
    # ------------------------------------------------------------------
    def _on_sensitive_feedback(self, summary: str, pan: float) -> None:
        """节点 04：暂停呼吸慢震 -> 播放有力双震 -> 自然平和地确认敏感操作。"""
        self.audio.stop_wait_pulse()
        self.audio.stop_speech()
        self.audio.play_haptic(HapticPattern.SENSITIVE_DOUBLE, pan=pan)
        time.sleep(0.42)
        prompt = f"注意一下哦，{summary}。确认的话按一下回车，不想执行按退出键就行。"
        self.tts.speak(prompt, pan=pan, interrupt=False, block=False)

    def _on_stage_progress(self, stage_text: str) -> None:
        """节点 02：调试进度仅推送给明眼测试者的可视化监控条，绝不向视障用户播报内部技术步骤。"""
        clean = strip_emoji(stage_text).strip()
        if not clean or self._task_cancel.is_set() or self.confirm_gate.is_pending:
            return
        self._set_node(FeedbackNode.NODE_02_WAITING, "处理中", clean)
        self.bus.emit("cli_stream", line=clean)

    # ------------------------------------------------------------------
    # 按键交互入口（测试版替代实体交互棒）
    # ------------------------------------------------------------------
    def on_ptt_start(self) -> None:
        """节点 01（按下）：若正在播报/运行则先毫秒打断，立即轻震并开麦收音。"""
        self._ptt_generation += 1
        if self._busy or self.audio.is_speaking:
            self._abort_current_work(silent=True)

        self._set_node(FeedbackNode.NODE_01_LISTEN, "收声即回响", "正在聆听，松开空格立即发送")
        self.audio.play_haptic(HapticPattern.START_LISTEN, pan=0.0)
        ok = self.mic.start()
        if not ok:
            self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
            self.tts.speak_async("未检测到可用麦克风，请检查电脑录音设备。", interrupt=True)
            self._set_node(FeedbackNode.IDLE, "待机中", "麦克风异常")

    def on_ptt_end(self) -> None:
        """节点 01（松手）：立即响起柔和轻提示音确认已收到，后台识别并执行。"""
        if not self.mic.is_recording:
            return
        audio_data, duration = self.mic.stop()
        # 毫秒级松手回响：不等识别完成立刻告知“已听清、开始办”
        self.audio.play_haptic(HapticPattern.RECEIVED_CHIME, pan=0.0)

        if duration < 0.22:
            self._set_node(FeedbackNode.IDLE, "待机中", "按键过短")
            return

        ptt_gen = self._ptt_generation
        self._set_node(FeedbackNode.NODE_02_WAITING, "识别与推进", f"已收到 {duration:.1f} 秒语音，正在听写")
        threading.Thread(
            target=self._process_recorded_audio,
            args=(audio_data, ptt_gen),
            name="shengban-voice-task",
            daemon=True,
        ).start()

    def _process_recorded_audio(self, audio_data, ptt_gen: int) -> None:
        if ptt_gen != self._ptt_generation:
            return
        self.audio.start_wait_pulse()
        try:
            text = self.asr.transcribe(audio_data, sample_rate=self.mic.sr)
        except Exception as exc:
            logger.error("语音识别异常: %s", exc)
            text = ""

        # 若听写期间用户又按下空格或按 Esc 打断，直接作废旧录音，避免并发抢占新指令
        if ptt_gen != self._ptt_generation:
            return

        if not text:
            self.audio.stop_wait_pulse()
            self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
            self._set_node(FeedbackNode.IDLE, "待机中", "未听清语音")
            self.tts.speak_async("刚才没太听清，您按住空格再跟我说一遍吧。", interrupt=True)
            return

        self.bus.emit("transcript", text=text)

        # 若当前正处于敏感双震等待确认态，用户也支持直接语音说“确认/取消”
        if self.confirm_gate.is_pending:
            self.audio.stop_wait_pulse()
            if any(k in text for k in ("确认", "放行", "同意", "好的", "执行", "写吧")):
                self.on_confirm_accept()
            else:
                self.on_interrupt()
            return

        self.submit_text_command(text)

    @staticmethod
    def _is_replay_request(clean: str) -> bool:
        return len(clean) <= 14 and any(p in clean for p in _REPLAY_PHRASES)

    @staticmethod
    def _is_short_greeting(clean: str) -> bool:
        return len(clean) <= 10 and any(p in clean for p in _GREETING_PHRASES)

    def submit_text_command(self, text: str) -> None:
        """主任务执行入口：瞬时重播拦截 + 干净三拍反馈（已听到 -> 安静干活 -> 直接给结论）。"""
        clean = strip_emoji(text).strip()
        if not clean:
            return

        self.bus.emit("transcript", text=clean)

        # 0. 语音“再说一遍 / 没听清”瞬时重播上一条实质性回答（<0.05s，不重跑工具或大模型）
        if self._is_replay_request(clean):
            self.audio.stop_wait_pulse()
            seg = self.audio.replay_last_reply()
            if seg is not None:
                self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=seg.pan)
                self._set_node(FeedbackNode.NODE_05_VERIFY, "重播上一条", seg.text)
            else:
                self.tts.speak_async("我刚才还没给您讲过内容呢，您按住空格直接问我就行。", interrupt=True)
                self._set_node(FeedbackNode.IDLE, "待机中", "暂无可重播内容")
            return

        with self._task_lock:
            self._busy = True
            self._task_cancel.clear()
            self._last_stage_spoken_ts = 0.0

        self._set_node(FeedbackNode.NODE_02_WAITING, "工作中", f"已听到：{clean}")
        self.audio.start_wait_pulse()

        # 第一拍：温和平缓确认“已听到您说 xxx，我这就帮您看”（简短打招呼直接秒回，无需额外应答）
        if not self._is_short_greeting(clean):
            quoted = clean if len(clean) <= 22 else clean[:22] + "等"
            self.tts.speak_async(f"听到了，您说的是，{quoted}，我这就帮您看。", pan=0.0, interrupt=True)

        # 第二拍：安静干活仅留轻微呼吸慢震；若超过 12 秒才补一句轻声安抚（全程最多 1 次）
        reassurance_done = threading.Event()

        def _reassure_once() -> None:
            if (
                not reassurance_done.is_set()
                and not self._task_cancel.is_set()
                and not self.confirm_gate.is_pending
                and not self.audio.is_speaking
            ):
                self.tts.speak_async("还在帮您整理呢，稍等一下。", pan=0.0, interrupt=False)

        slow_timer = threading.Timer(12.0, _reassure_once)
        slow_timer.daemon = True
        slow_timer.start()

        try:
            result = self._dispatch_brain(clean)
            reassurance_done.set()
            slow_timer.cancel()

            if self._task_cancel.is_set() or result.get("cancelled"):
                self._set_node(FeedbackNode.NODE_03_INTERRUPT, "已打断取消", result.get("error", "操作已取消"))
                if result.get("cancelled") and result.get("error") and not self._task_cancel.is_set():
                    self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
                    self.tts.speak(result["error"], interrupt=True)
                return

            # 第三拍：干完活直接播报提炼好的核心回答（自动写入 last_reply 供“再说一遍”瞬时重播）
            if result.get("ok"):
                reply = strip_emoji(str(result.get("reply") or result.get("summary") or "已经帮您办好了。"))
                x_ratio = result.get("x_ratio")
                pan = self.tts.x_ratio_to_pan(x_ratio) if x_ratio is not None else 0.0
                self.audio.stop_wait_pulse()
                self._set_node(FeedbackNode.NODE_05_VERIFY, "已完成", reply)
                self.audio.play_haptic(HapticPattern.SUCCESS_CRISP, pan=pan)
                self.tts.speak(reply, pan=pan, interrupt=True, is_reply=True)
            else:
                err = strip_emoji(str(result.get("error") or "刚刚出了点小状况，您稍后再试一下吧。"))
                self.audio.stop_wait_pulse()
                self._set_node(FeedbackNode.NODE_05_VERIFY, "异常提示", err)
                self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
                self.tts.speak(err, pan=0.0, interrupt=True, is_reply=True)
        except Exception as exc:
            reassurance_done.set()
            slow_timer.cancel()
            logger.exception("任务执行未捕获异常")
            self.audio.stop_wait_pulse()
            self._set_node(FeedbackNode.NODE_05_VERIFY, "异常提示", str(exc))
            self.audio.play_haptic(HapticPattern.ERROR_LONG, pan=0.0)
            self.tts.speak("刚刚处理时遇到点问题，麻烦您再试一次。", interrupt=True)
        finally:
            reassurance_done.set()
            slow_timer.cancel()
            self.audio.stop_wait_pulse()
            with self._task_lock:
                self._busy = False

    def _dispatch_brain(self, user_text: str) -> Dict[str, Any]:
        """优先直调华为云 CodeArts CLI 流式执行；未配 AK/SK、目录未信任或超时时平滑降级本地直连引擎。"""
        if (
            str(self.cfg.get("brain.mode", "codearts_cli")) == "codearts_cli"
            and self.cli.is_ready
            and not self.cli._skip_until_restart
        ):
            self._on_stage_progress("已接通 CodeArts CLI，正在流式规划步骤")
            res = self.cli.run_stream(
                user_text=user_text,
                on_stage=self._on_stage_progress,
                on_stream_log=lambda line: self.bus.emit("cli_stream", line=line),
            )
            if res.get("ok") or res.get("cancelled"):
                return res
            should_fallback = bool(
                (res.get("auth_error") or res.get("untrusted_folder") or res.get("timeout"))
                and self.cfg.get("brain.auto_fallback_local", True)
            )
            if not should_fallback:
                return res

            if res.get("untrusted_folder"):
                notice = "CodeArts 目录尚未信任，已自动切入本地引擎"
                self.bus.emit("cli_stream", line=notice)
            elif res.get("timeout"):
                self.bus.emit("cli_stream", line="CodeArts CLI 响应超时，已自动切入本地引擎")
            else:
                self.bus.emit("cli_stream", line="CodeArts CLI 凭证未激活，自动切入本地引擎")

        return self.local_router.route_and_execute(
            utterance=user_text,
            on_stage=self._on_stage_progress,
            is_cancelled=lambda: self._task_cancel.is_set(),
        )

    def _abort_current_work(self, silent: bool = False) -> None:
        self._ptt_generation += 1
        self._task_cancel.set()
        self.audio.stop_wait_pulse()
        self.audio.stop_speech()
        if self.confirm_gate.is_pending:
            self.confirm_gate.resolve(False)
        self.cli.interrupt()
        if not silent:
            self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
            self._set_node(FeedbackNode.NODE_03_INTERRUPT, "随叫随停", "已立即停止当前播报与任务")

    def on_interrupt(self) -> None:
        """节点 03（按下 Esc）：毫秒级打断语音、中止 CLI 或拒绝敏感操作。"""
        was_confirm = self.confirm_gate.is_pending
        self._abort_current_work(silent=False)
        if was_confirm:
            self.tts.speak_async("已取消该敏感操作。", interrupt=True)

    def on_confirm_accept(self) -> None:
        """节点 04（按下 Enter）：放行当前挂起的敏感动作。"""
        if self.confirm_gate.is_pending:
            self.audio.stop_speech()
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
        msg = "已恢复声伴空格按住说话监听。" if enabled else "已暂停空格监听，现在可以正常打字。"
        self.tts.speak_async(msg, interrupt=True)

    def on_segment_nav(self, delta: int) -> None:
        seg = self.audio.replay_segment(delta)
        if seg:
            self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=seg.pan)
        else:
            self.tts.speak_async("暂无可重听的历史播报段落。", interrupt=True)

    def on_rate_change(self, delta: int) -> None:
        new_rate = self.tts.adjust_rate(delta)
        self.audio.play_haptic(HapticPattern.INTERRUPT_SHORT, pan=0.0)
        self.tts.speak_async(f"当前语速已调至百分之 {100 + new_rate}。", interrupt=True)

    def on_privacy_help(self) -> None:
        threading.Thread(
            target=lambda: self.submit_text_command("隐私打码脱敏截图求助"),
            daemon=True,
        ).start()

    def on_toggle_hud(self) -> None:
        if self._hud_toggle_cb:
            self._hud_toggle_cb()

    # ------------------------------------------------------------------
    # 工具统一分发与零端口命名管道处理（MCP 与 LocalRouter 共用）
    # ------------------------------------------------------------------
    def _handle_ipc_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        op = req.get("op")
        if op == "tool":
            return self.execute_tool(str(req.get("tool", "")), dict(req.get("args") or {}))
        if op == "progress":
            self._on_stage_progress(str(req.get("text", "")))
            return {"ok": True}
        return {"ok": False, "error": f"未知管道操作: {op}"}

    def execute_tool(self, tool_name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """统一工具执行入口：供 CodeArts CLI MCP Server 与本地直连路由共同调用。"""
        logger.info("执行工具 [%s] args=%s", tool_name, args)
        self.bus.emit("cli_stream", line=f"调用工具 {tool_name}")

        if tool_name == "office_analyze_excel":
            return self.office.analyze_excel(
                file_query=str(args.get("file_query", "报销表")),
                target_column=str(args.get("target_column", "")),
                category_filter=str(args.get("category_filter", "")),
            )
        if tool_name == "office_append_word":
            return self.office.append_word_summary(
                file_query=str(args.get("file_query", "月度汇总")),
                content_to_append=str(args.get("content_to_append", "")),
                confirm_description=args.get("confirm_description"),
            )
        if tool_name == "office_read_word":
            return self.office.read_word(file_query=str(args.get("file_query", "月度汇总")))
        if tool_name == "web_open_demo_shop":
            return self.web.open_demo_shop_page()
        if tool_name == "web_scan_zones":
            return self.web.scan_and_denoise_page()
        if tool_name == "web_read_zone":
            return self.web.read_zone(
                zone_id=int(args.get("zone_id", 2)),
                item_index=args.get("item_index"),
            )
        if tool_name == "web_act_zone":
            return self.web.act_on_zone(
                zone_id=int(args.get("zone_id", 2)),
                action=str(args.get("action", "click")),
                item_index=int(args.get("item_index", 1)),
                input_text=str(args.get("input_text", "")),
            )
        if tool_name == "desktop_clear_screen":
            return self.desktop.clear_desktop()
        if tool_name == "desktop_launch_app":
            return self.desktop.launch_or_focus_app(
                app_query=str(args.get("app_query", "")),
                clear_screen=bool(args.get("clear_screen", True)),
                scale_pct=int(args.get("scale_pct", 175)),
            )
        if tool_name == "desktop_list_windows":
            wins = self.desktop.list_windows()
            titles = [w["title"] for w in wins[:8]]
            return {"ok": True, "windows": wins, "summary": f"当前桌面共有 {len(wins)} 个主要窗口：{'、'.join(titles)}。"}
        if tool_name == "desktop_focus_and_scale":
            return self.desktop.focus_and_scale_window(
                app_query=str(args.get("app_query", "")),
                scale_pct=int(args.get("scale_pct", 175)),
                clear_screen=bool(args.get("clear_screen", True)),
            )
        if tool_name == "desktop_inspect_ui":
            sweep_arg = args.get("sweep_scroll")
            return self.desktop.inspect_window_elements(
                app_query=str(args.get("app_query", "")),
                force_ocr=bool(args.get("force_ocr", False)),
                sweep_scroll=None if sweep_arg is None else bool(sweep_arg),
            )
        if tool_name == "desktop_click_element":
            return self.desktop.click_element(
                index=args.get("index"),
                text_query=str(args.get("text_query", "")),
            )
        if tool_name == "desktop_find_wechat_file":
            return self.desktop.find_wechat_or_recent_file(
                keyword=str(args.get("keyword", "报名表")),
                copy_to_desktop=bool(args.get("copy_to_desktop", True)),
            )
        if tool_name == "privacy_redacted_capture":
            return self.privacy.capture_redacted()
        if tool_name == "undo_last_action":
            ok, msg = self.snapshots.undo_last()
            return {"ok": ok, "summary": msg, "error": "" if ok else msg}

        return {"ok": False, "error": f"未注册的本地工具：{tool_name}"}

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
