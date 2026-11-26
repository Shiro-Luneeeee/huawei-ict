"""双轨低延迟实时混音引擎（独立人声轨 + 嗡嗡震动轨 + 双耳立体声 + 声卡自检恢复）。"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, List, Optional, Tuple

import numpy as np
import sounddevice as sd

from app.events import EventBus, strip_emoji
from app.feedback.haptic_synth import HapticPattern, HapticSynthesizer

logger = logging.getLogger("shengban.audio")


@dataclass
class SpokenSegment:
    text: str
    pan: float = 0.0
    pcm: Optional[np.ndarray] = None  # float32 stereo (N, 2)


class AudioEngine:
    """持续常驻的低延迟双轨输出引擎，支持 <15ms 瞬时打断语音与背景呼吸慢震。"""

    def __init__(
        self,
        event_bus: EventBus,
        sample_rate: int = 44100,
        blocksize: int = 512,
        speech_volume: float = 0.92,
        buzz_volume: float = 0.72,
        wait_pulse_interval: float = 1.45,
        watchdog_interval: float = 3.0,
        output_device_query: str = "",
    ) -> None:
        self.bus = event_bus
        self.sr = sample_rate
        self.blocksize = blocksize
        self.speech_volume = float(speech_volume)
        self.buzz_volume = float(buzz_volume)
        self.wait_pulse_interval = float(wait_pulse_interval)
        self.watchdog_interval = float(watchdog_interval)
        self.output_device_query = (output_device_query or "").strip()

        self.synth = HapticSynthesizer(sample_rate=self.sr)

        self._lock = threading.Lock()
        self._speech_chunks: Deque[np.ndarray] = deque()
        self._haptic_chunks: Deque[np.ndarray] = deque()
        self._speech_generation = 0
        self._is_speaking = False
        self._current_pan = 0.0
        self._last_rms = 0.0
        self._last_rms_emit = 0.0

        # 段落历史（用于 Alt+Up / Alt+Down 切段重听/跳过）
        self._segment_history: List[SpokenSegment] = []
        self._segment_cursor: int = -1
        # 最近一条实质性回复缓存（用于语音说“再说一遍”瞬时原声重播，不被简短应答覆盖）
        self._last_reply_segment: Optional[SpokenSegment] = None

        # 后台呼吸慢震状态
        self._wait_pulse_active = False
        self._wait_pulse_thread: Optional[threading.Thread] = None
        self._stop_flag = threading.Event()

        # 输出流与设备自检恢复
        self._stream: Optional[sd.OutputStream] = None
        self._active_device_name: str = ""
        self._watchdog_thread: Optional[threading.Thread] = None

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._is_speaking or bool(self._speech_chunks)

    @property
    def speech_generation(self) -> int:
        with self._lock:
            return self._speech_generation

    @property
    def active_device_name(self) -> str:
        return self._active_device_name

    def start(self) -> None:
        self._stop_flag.clear()
        self._open_stream()
        self._wait_pulse_thread = threading.Thread(
            target=self._wait_pulse_loop, name="shengban-wait-pulse", daemon=True
        )
        self._wait_pulse_thread.start()

        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="shengban-audio-watchdog", daemon=True
        )
        self._watchdog_thread.start()

    def stop(self) -> None:
        self._stop_flag.set()
        self.stop_wait_pulse()
        self.stop_speech()
        self._close_stream()

    def _query_default_output_info(self) -> Tuple[Optional[int], str]:
        try:
            if self.output_device_query:
                ql = self.output_device_query.lower()
                for idx, d in enumerate(sd.query_devices()):
                    if d.get("max_output_channels", 0) >= 2 and ql in str(d.get("name", "")).lower():
                        return int(idx), str(d.get("name", "指定输出设备"))
            default_out = sd.default.device[1]
            if default_out is None or default_out < 0:
                info = sd.query_devices(kind="output")
                return info.get("index"), str(info.get("name", "默认扬声器"))
            info = sd.query_devices(default_out)
            return int(default_out), str(info.get("name", "默认扬声器"))
        except Exception:
            return None, "未知音频设备"

    def _open_stream(self) -> bool:
        self._close_stream()
        dev_idx, dev_name = self._query_default_output_info()
        try:
            kwargs = dict(
                samplerate=self.sr,
                blocksize=self.blocksize,
                channels=2,
                dtype="float32",
                latency="low",
                callback=self._audio_callback,
            )
            if dev_idx is not None:
                kwargs["device"] = dev_idx
            self._stream = sd.OutputStream(**kwargs)
            self._stream.start()
            self._active_device_name = dev_name
            logger.info("音频引擎已启动，输出设备：%s (index=%s)", dev_name, dev_idx)
            self.bus.emit("audio_device", device=dev_name, status="ready")
            return True
        except Exception as exc:
            logger.warning("音频输出流启动失败: %s", exc)
            self._stream = None
            return False

    def _close_stream(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _audio_callback(self, outdata: np.ndarray, frames: int, time_info, status) -> None:
        out = np.zeros((frames, 2), dtype=np.float32)

        with self._lock:
            speech_block = self._pop_frames(self._speech_chunks, frames)
            haptic_block = self._pop_frames(self._haptic_chunks, frames)
            speaking_now = bool(self._speech_chunks) or bool(np.any(speech_block))
            self._is_speaking = speaking_now

        # 说话时自动微降背景呼吸震动音量，确保人声始终清晰透亮
        if speaking_now:
            out += speech_block * self.speech_volume
            out += haptic_block * 0.72
        else:
            out += haptic_block

        np.tanh(out, out=out)
        outdata[:] = out

        # 实时推送电平给可选演示监控浮条（节流至 ~20Hz）
        now = time.monotonic()
        if now - self._last_rms_emit >= 0.05:
            rms = float(np.sqrt(np.mean(out * out)))
            if rms > 0.004 or self._last_rms > 0.004:
                self._last_rms = rms
                self._last_rms_emit = now
                self.bus.emit("audio_level", rms=round(min(rms * 3.2, 1.0), 3), pan=round(self._current_pan, 2))

    @staticmethod
    def _pop_frames(queue: Deque[np.ndarray], frames: int) -> np.ndarray:
        if not queue:
            return np.zeros((frames, 2), dtype=np.float32)
        out = np.zeros((frames, 2), dtype=np.float32)
        filled = 0
        while filled < frames and queue:
            head = queue[0]
            need = frames - filled
            take = min(need, len(head))
            out[filled : filled + take] = head[:take]
            filled += take
            if take == len(head):
                queue.popleft()
            else:
                queue[0] = head[take:]
        return out

    def play_haptic(self, pattern: HapticPattern, pan: float = 0.0) -> None:
        """立即叠加播放指定触觉模拟“嗡嗡声”。"""
        if self._stream is None or not self._stream.active:
            self._open_stream()
        stereo = self.synth.render(pattern, pan=pan, volume=self.buzz_volume)
        with self._lock:
            self._haptic_chunks.append(stereo)
            self._current_pan = pan
        self.bus.emit("haptic", pattern=pattern.value, pan=round(pan, 2))

    def enqueue_speech_pcm(
        self,
        stereo_pcm: np.ndarray,
        text: str = "",
        pan: float = 0.0,
        expected_generation: Optional[int] = None,
        record_history: bool = True,
        is_reply: bool = False,
    ) -> bool:
        """将合成好的双耳立体声人声放入播放队列。若期间已被打断则自动丢弃。"""
        if stereo_pcm is None or len(stereo_pcm) == 0:
            return False
        if self._stream is None or not self._stream.active:
            self._open_stream()
        with self._lock:
            if expected_generation is not None and expected_generation != self._speech_generation:
                return False
            pcm_f32 = stereo_pcm.astype(np.float32, copy=False)
            self._speech_chunks.append(pcm_f32)
            self._is_speaking = True
            self._current_pan = pan
            if record_history and text:
                seg = SpokenSegment(text=strip_emoji(text), pan=pan, pcm=pcm_f32)
                self._segment_history.append(seg)
                if len(self._segment_history) > 30:
                    self._segment_history.pop(0)
                self._segment_cursor = len(self._segment_history) - 1
                if is_reply:
                    self._last_reply_segment = seg
        return True

    def stop_speech(self) -> int:
        """毫秒级截断当前语音播报，递增版本号防止在途 TTS 回填。"""
        with self._lock:
            self._speech_generation += 1
            self._speech_chunks.clear()
            self._is_speaking = False
            gen = self._speech_generation
        self.bus.emit("speech_stopped", generation=gen)
        return gen

    def wait_until_speech_done(self, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while self.is_speaking and time.monotonic() < deadline and not self._stop_flag.is_set():
            time.sleep(0.03)

    def replay_last_reply(self) -> Optional[SpokenSegment]:
        """响应语音“再说一遍 / 没听清”：0 延迟直接重播上一条实质性回答音频，绝不重跑工具或大模型。"""
        with self._lock:
            seg = self._last_reply_segment or (self._segment_history[-1] if self._segment_history else None)
        if seg is None:
            return None
        self.stop_speech()
        if seg.pcm is not None:
            self.enqueue_speech_pcm(seg.pcm, text=seg.text, pan=seg.pan, record_history=False, is_reply=False)
            self.bus.emit("speech_text", text=seg.text, pan=round(seg.pan, 2), replayed=True)
        return seg

    def set_last_reply(self, text: str, pan: float, pcm_chunks: List[np.ndarray]) -> None:
        """将按自然短句分段合成的多段音频合并记为完整上一条回答，供“再说一遍”整段重播。"""
        valid = [c.astype(np.float32, copy=False) for c in pcm_chunks if c is not None and len(c) > 0]
        if not valid or not text:
            return
        merged = valid[0] if len(valid) == 1 else np.concatenate(valid, axis=0)
        with self._lock:
            self._last_reply_segment = SpokenSegment(text=strip_emoji(text), pan=pan, pcm=merged)

    def replay_segment(self, delta: int) -> Optional[SpokenSegment]:
        """响应侧面滚轮（Alt+Up / Alt+Down）重听上一段或切下一段。"""
        with self._lock:
            if not self._segment_history:
                return None
            new_idx = int(np.clip(self._segment_cursor + delta, 0, len(self._segment_history) - 1))
            self._segment_cursor = new_idx
            seg = self._segment_history[new_idx]
        self.stop_speech()
        if seg.pcm is not None:
            self.enqueue_speech_pcm(seg.pcm, text=seg.text, pan=seg.pan, record_history=False)
            self.bus.emit("speech_text", text=seg.text, pan=round(seg.pan, 2), replayed=True)
        return seg

    def start_wait_pulse(self) -> None:
        self._wait_pulse_active = True

    def stop_wait_pulse(self) -> None:
        self._wait_pulse_active = False

    def _wait_pulse_loop(self) -> None:
        while not self._stop_flag.is_set():
            if self._wait_pulse_active:
                self.play_haptic(HapticPattern.WAIT_SLOW_PULSE, pan=0.0)
                slept = 0.0
                while slept < self.wait_pulse_interval and self._wait_pulse_active and not self._stop_flag.is_set():
                    time.sleep(0.08)
                    slept += 0.08
            else:
                time.sleep(0.08)

    def _watchdog_loop(self) -> None:
        """细节 01：音频输出通道自检恢复（监测耳机插拔、蓝牙断连或声卡异常）。"""
        while not self._stop_flag.is_set():
            time.sleep(self.watchdog_interval)
            if self._stop_flag.is_set():
                break
            try:
                stream_dead = self._stream is None or not self._stream.active
                _, current_name = self._query_default_output_info()
                device_changed = bool(current_name) and current_name != self._active_device_name
                if stream_dead or device_changed:
                    logger.info("检测到音频输出变动（原：%s -> 新：%s），自动恢复通道", self._active_device_name, current_name)
                    try:
                        sd._terminate()
                        sd._initialize()
                    except Exception:
                        pass
                    if self._open_stream():
                        self.play_haptic(HapticPattern.RECEIVED_CHIME, pan=0.0)
                        self.bus.emit("audio_recovered", device=self._active_device_name)
            except Exception as exc:
                logger.debug("音频巡检异常: %s", exc)
