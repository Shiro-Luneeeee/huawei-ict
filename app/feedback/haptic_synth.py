"""拟真线性震动马达“嗡嗡声”波形实时合成器。

测试版用电脑扬声器/耳机输出物理质感的低频“嗡嗡”声替代线性马达震动，
将总体方案五大节点的触觉反馈全部做出一听即辨的清晰区分度。
"""
from __future__ import annotations

from enum import Enum
import numpy as np


class HapticPattern(str, Enum):
    START_LISTEN = "start_listen"          # 01 按下收声：干脆轻震一下
    RECEIVED_CHIME = "received_chime"      # 01 松手确认：柔和轻提示音（不等云端立刻响）
    WAIT_SLOW_PULSE = "wait_slow_pulse"    # 02 等待推进：呼吸感温和慢震
    INTERRUPT_SHORT = "interrupt_short"    # 03 随叫随停：清脆短震回应
    SENSITIVE_DOUBLE = "sensitive_double"  # 04 敏感拦截：两次有力重低音双震
    SUCCESS_CRISP = "success_crisp"        # 05 核验通过：清脆单震收尾
    ERROR_LONG = "error_long"              # 05 异常超时：低沉明显长震


def _apply_pan(mono: np.ndarray, pan: float = 0.0) -> np.ndarray:
    """等功率双耳声场定位（pan: -1.0 左耳 .. 0.0 居中 .. +1.0 右耳）。"""
    pan = float(np.clip(pan, -1.0, 1.0))
    angle = (pan + 1.0) * (np.pi / 4.0)
    left = mono * np.cos(angle)
    right = mono * np.sin(angle)
    return np.column_stack((left, right)).astype(np.float32)


def _lra_buzz(
    sr: int,
    duration_ms: float,
    freq_hz: float,
    freq_end_hz: float | None = None,
    gain: float = 0.55,
    warmth: float = 0.28,
    envelope: str = "hann",
    tremolo_hz: float = 0.0,
) -> np.ndarray:
    """物理建模线性共振马达（LRA）贴桌面/手心的低频嗡嗡质感。"""
    n = max(1, int(sr * duration_ms / 1000.0))
    t = np.linspace(0.0, duration_ms / 1000.0, n, endpoint=False, dtype=np.float64)

    if freq_end_hz is None or abs(freq_end_hz - freq_hz) < 1e-3:
        phase = 2.0 * np.pi * freq_hz * t
    else:
        freqs = np.linspace(freq_hz, freq_end_hz, n)
        phase = 2.0 * np.pi * np.cumsum(freqs) / sr

    # 基频低音嗡鸣 + 温润二/三次谐波（确保笔记本小扬声器也能清晰听出马达质感）
    sig = (
        0.66 * np.sin(phase)
        + warmth * np.sin(2.0 * phase + 0.35)
        + (warmth * 0.42) * np.sin(3.0 * phase + 0.7)
        + 0.06 * np.sin(4.0 * phase)
    )

    if tremolo_hz > 0.0:
        sig *= 0.84 + 0.16 * np.sin(2.0 * np.pi * tremolo_hz * t)

    if envelope == "crisp":
        attack = max(1, int(n * 0.10))
        release = max(1, int(n * 0.45))
        env = np.ones(n, dtype=np.float64)
        env[:attack] = np.linspace(0.0, 1.0, attack) ** 0.7
        env[-release:] = np.linspace(1.0, 0.0, release) ** 1.6
    elif envelope == "breath":
        env = np.sin(np.pi * t / (duration_ms / 1000.0)) ** 1.8
    elif envelope == "firm":
        attack = max(1, int(n * 0.08))
        release = max(1, int(n * 0.22))
        env = np.ones(n, dtype=np.float64)
        env[:attack] = np.linspace(0.0, 1.0, attack)
        env[-release:] = np.linspace(1.0, 0.0, release) ** 1.4
    else:
        env = np.hanning(n)

    out = sig * env * gain
    return np.tanh(out).astype(np.float32)


def _soft_tone(sr: int, duration_ms: float, freq_hz: float, gain: float = 0.26) -> np.ndarray:
    """柔和木琴/水滴提示音，绝不刺耳。"""
    n = max(1, int(sr * duration_ms / 1000.0))
    t = np.linspace(0.0, duration_ms / 1000.0, n, endpoint=False, dtype=np.float64)
    sig = 0.80 * np.sin(2.0 * np.pi * freq_hz * t) + 0.20 * np.sin(4.0 * np.pi * freq_hz * t)
    attack = max(1, int(sr * 0.008))
    env = np.exp(-t * 18.0)
    env[:attack] *= np.linspace(0.0, 1.0, min(attack, n))
    return (sig * env * gain).astype(np.float32)


class HapticSynthesizer:
    """预合成并缓存各种震动模拟波形，毫秒级零开销触发。"""

    def __init__(self, sample_rate: int = 44100) -> None:
        self.sr = sample_rate
        self._mono_cache: dict[HapticPattern, np.ndarray] = {}
        self._build_all()

    def _build_all(self) -> None:
        sr = self.sr

        # 01 按下收声：轻震一下（68ms 118Hz -> 104Hz）
        self._mono_cache[HapticPattern.START_LISTEN] = _lra_buzz(
            sr, duration_ms=68, freq_hz=118, freq_end_hz=104, gain=0.58, warmth=0.32, envelope="crisp"
        )

        # 01 松手收到：柔和轻提示音（双音柔和收口，共 155ms）
        t1 = _soft_tone(sr, 75, 523.25, gain=0.26)   # C5
        t2 = _soft_tone(sr, 95, 659.25, gain=0.24)   # E5
        overlap = int(sr * 0.025)
        chime = np.zeros(len(t1) + len(t2) - overlap, dtype=np.float32)
        chime[: len(t1)] += t1
        chime[len(t1) - overlap :] += t2
        self._mono_cache[HapticPattern.RECEIVED_CHIME] = chime

        # 02 等待过程：呼吸感温和慢震（260ms 极柔和低频 76Hz 嗡……）
        self._mono_cache[HapticPattern.WAIT_SLOW_PULSE] = _lra_buzz(
            sr, duration_ms=260, freq_hz=76, freq_end_hz=72, gain=0.26, warmth=0.24, envelope="breath"
        )

        # 03 随叫随停：干脆短震回应（48ms 148Hz -> 96Hz）
        self._mono_cache[HapticPattern.INTERRUPT_SHORT] = _lra_buzz(
            sr, duration_ms=48, freq_hz=148, freq_end_hz=96, gain=0.62, warmth=0.36, envelope="crisp"
        )

        # 04 敏感动作拦截：两次有力双震（“嗡—— 嗡——！”）
        p1 = _lra_buzz(sr, duration_ms=145, freq_hz=96, freq_end_hz=92, gain=0.82, warmth=0.42, envelope="firm")
        gap = np.zeros(int(sr * 0.088), dtype=np.float32)
        p2 = _lra_buzz(sr, duration_ms=160, freq_hz=104, freq_end_hz=95, gain=0.88, warmth=0.44, envelope="firm")
        self._mono_cache[HapticPattern.SENSITIVE_DOUBLE] = np.concatenate([p1, gap, p2])

        # 05 核验通过：清脆单震 + 极轻明快收尾音
        b_ok = _lra_buzz(sr, duration_ms=95, freq_hz=124, freq_end_hz=136, gain=0.62, warmth=0.30, envelope="crisp")
        spark = _soft_tone(sr, 95, 783.99, gain=0.18)  # G5 极轻点亮
        out_ok = np.zeros(max(len(b_ok), len(spark)), dtype=np.float32)
        out_ok[: len(b_ok)] += b_ok
        out_ok[: len(spark)] += spark
        self._mono_cache[HapticPattern.SUCCESS_CRISP] = np.tanh(out_ok).astype(np.float32)

        # 05 异常 / 超时 / 遮挡：低沉长震（480ms 68Hz 持续震感）
        self._mono_cache[HapticPattern.ERROR_LONG] = _lra_buzz(
            sr,
            duration_ms=480,
            freq_hz=72,
            freq_end_hz=62,
            gain=0.78,
            warmth=0.42,
            envelope="firm",
            tremolo_hz=14.0,
        )

    def render(self, pattern: HapticPattern, pan: float = 0.0, volume: float = 0.72) -> np.ndarray:
        mono = self._mono_cache[pattern] * float(np.clip(volume, 0.0, 1.2))
        return _apply_pan(mono, pan=pan)
