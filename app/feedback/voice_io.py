"""语音收发与双轨引擎（麦克风录音 + 华为云 SIS / 本机 Faster-Whisper + Edge-TTS 双耳立体声）。"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.request
import wave
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import av
import edge_tts
import numpy as np
import requests
import sounddevice as sd

from app.config import AppConfig
from app.events import EventBus, strip_emoji
from app.feedback.audio_engine import AudioEngine
from app.feedback.huawei_signer import sign_huawei_request
from app.feedback.huawei_sis_client import (
    VOICE_PRESETS,
    HuaweiSISClient,
    RealtimeASRStream,
    normalize_speech_pcm,
)

logger = logging.getLogger("shengban.voice")

_CUDA_DLL_REGISTERED = False
_CUDA_DLL_HANDLES: List[Any] = []


def _register_cuda_dll_dirs() -> List[str]:
    """确保 Windows Python 环境能定位 pip 安装的 nvidia-cublas-cu12 / nvidia-cudnn-cu12 动态库。"""
    global _CUDA_DLL_REGISTERED
    added: List[str] = []
    if _CUDA_DLL_REGISTERED:
        return added
    _CUDA_DLL_REGISTERED = True

    cand_dirs: List[Path] = []
    for sp in list(sys.path):
        if not sp:
            continue
        p = Path(sp)
        for root_cand in (p / "nvidia", p / "Lib" / "site-packages" / "nvidia"):
            if root_cand.exists() and root_cand.is_dir():
                for bin_dir in root_cand.glob("*/bin"):
                    if bin_dir.is_dir():
                        cand_dirs.append(bin_dir)

    seen = set()
    cur_path = os.environ.get("PATH", "")
    path_parts = [x for x in cur_path.split(os.pathsep) if x]
    for d in cand_dirs:
        ds = str(d.resolve())
        key = ds.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if hasattr(os, "add_dll_directory"):
                _CUDA_DLL_HANDLES.append(os.add_dll_directory(ds))
            if ds not in path_parts:
                path_parts.insert(0, ds)
            added.append(ds)
        except Exception:
            pass
    if added:
        os.environ["PATH"] = os.pathsep.join(path_parts)
        logger.info("已注入 CUDA12 动态库路径 (%d 个): %s", len(added), added[0])
    return added


_RE_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_RE_MD_STYLE = re.compile(r"[`*_~#]+")
_RE_BULLET = re.compile(r"(?m)^\s*[-*•·]\s+")
_RE_MULTI_PUNCT = re.compile(r"([，。！？；])\1+")
_RE_UI_NOISE_TAIL = re.compile(
    r"(?:\s*[-—–]\s*(?:Single|EP|Album)\b|\bFavorited\b|\b\d+\s*minutes?(?:,\s*\d+\s*seconds?)?\b)",
    re.IGNORECASE,
)
_RE_TRACK_PREFIX = re.compile(r"\bTrack\s+(\d+)\b", re.IGNORECASE)
_RE_CODE_SERIAL = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{0,3})(\d{5,14})(?![A-Za-z0-9])")
_DIGIT_CN = {"0": "零", "1": "一", "2": "二", "3": "三", "4": "四", "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}


def _spell_digits(digits: str) -> str:
    return "".join(_DIGIT_CN.get(ch, ch) for ch in digits)


def humanize_for_blind_speech(text: str) -> str:
    """说话人话出口过滤网：彻底洗掉任何编程词/调试词/机械术语，用贴心朋友的自然口语说给盲人听。"""
    s = strip_emoji(text or "")
    if not s:
        return ""
    # 拦截极少数内部调试词，转译成平实人话
    jargon_map = (
        (r"检测到死循环[^。！？]*[。！？]?", "我刚才一下子没转过弯来，换个法子再帮你试一次。"),
        (r"(?:空的\s*)?`?skill`?\s*(?:调用|规程|包)?", ""),
        (r"(?:\b\d+号)?(?:Sidebar Actions|View Options|Skip Forward|Do Not Repeat)", ""),
        (r"(?:tool_call|MCP\s*Server|MCP\s*工具|MCP\s*协议|\bMCP\b|\bstdio\b|\bJSON-?RPC\b|\bJSON\b|\bSchema\b|\bSOP\b|\.?\bvdf\b|\.?\bacf\b|\bSQLite\b|\bwpndatabase\b|\bToast\b|\bPlaywright\b|OCRText|UIA|DOM|PID=\d+|RapidOCR|verified_evidence)", ""),
        (r"(?:文件资源管理器|Windows\s*Explorer|File\s*Explorer)", "看文件的窗口"),
        (r"(?:\bcmd(?:\.exe)?\b|命令提示符|命令行窗口|终端窗口|PowerShell)", "黑色小窗口"),
        (r"__pycache__|\.pyc\b|\.git\b", ""),
        (r"[A-Za-z]:\\(?:[^\\/\s，。！？:：\"'》]+[\\/])+([^\\/\s，。！？:：\"'》]+)", r"\1"),
        (r"([\w\u4e00-\u9fff-]+)\.(?:py|json|yaml|yml|bat|exe|lnk|md|ini)\b", r"\1"),
        (r"正在按照标准步骤帮您处理[。，,]?\s*", ""),
        (r"已执行并核验[：:，,]?\s*", "已经帮你办好啦，"),
        (r"核验通过[!！：:，,]?\s*", ""),
        (r"核验正文已完整写入[，,]?\s*", "内容都已经检查保存好啦，"),
        (r"共识别到\s*\d+\s*个(?:元素|控件|要素)[，,。]?", ""),
        (r"Alt\s*\+\s*F4", "关闭键"),
        (r"Ctrl\s*\+\s*[A-Za-z]", "快捷键"),
    )
    for pat, repl in jargon_map:
        s = re.sub(pat, repl, s, flags=re.IGNORECASE)
    # 去除机械英文控件前缀（如“1号Sidebar Actions”），保留中文口语区号
    s = re.sub(r"可以操作的选项有[：:]\s*(?:\d+号[^，。！？]{1,24}[、,，]?){2,}[，,。]?", "", s)
    s = re.sub(r"\b\d+号(?=[A-Za-z]{2,})", "", s)
    # 柔和礼貌敬语口语化，减少机器汇报腔
    s = s.replace("为您", "帮你").replace("请您", "你").replace("您稍等", "你稍等")
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"[，,]\s*[，,]+", "，", s)
    s = re.sub(r"。\s*。+", "。", s)
    return s.strip()


def _clean_for_speech(text: str) -> str:
    """将文本清洗为适合自然人声口语朗读的句子：剔除黑话/网址/Markdown 与界面杂音，平滑中英混读与编号。"""
    s = humanize_for_blind_speech(text or "")
    s = _RE_MD_LINK.sub(r"\1", s)
    s = _RE_URL.sub("", s)
    s = _RE_BULLET.sub("", s)
    s = _RE_MD_STYLE.sub("", s)
    s = _RE_UI_NOISE_TAIL.sub("", s)
    s = _RE_TRACK_PREFIX.sub(lambda m: f"第{m.group(1)}首 ", s)
    # 编号/学号/单号（如 B26090212）逐位口语化，防止 TTS 当成两千多万乱念
    s = _RE_CODE_SERIAL.sub(
        lambda m: f"{(m.group(1) + ' ') if m.group(1) else ''}{_spell_digits(m.group(2))}",
        s,
    )
    # 常见中英文紧贴处补一个轻量空格，防止语音连读吞字
    s = re.sub(r"([\u4e00-\u9fff])([A-Za-z]{2,})", r"\1 \2", s)
    s = re.sub(r"([A-Za-z]{2,})([\u4e00-\u9fff])", r"\1 \2", s)
    # 清除英文和句号间多余空格（如 "Angela 。" -> "Angela。"）
    s = re.sub(r"\s+([。！？!?，,])", r"\1", s)
    s = s.replace("【", "").replace("】", "，")
    s = s.replace("[", "").replace("]", "")
    s = re.sub(r"\s*\r?\n+\s*", "。", s)
    s = s.replace("|", "，").replace("/", "、")
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"[，,]\s*。", "。", s)
    s = _RE_MULTI_PUNCT.sub(r"\1", s)
    s = s.strip(" ，、")
    if not s:
        return ""
    if s[-1] not in "。！？!?":
        s += "。"
    return s


def _split_speech_clauses(clean_text: str, max_len: int = 160) -> List[str]:
    """按完整句末标点自然合并成整段（<=160 字），绝不在逗号处把一句话劈碎，保证语调连贯且减少重复建连卡顿。"""
    if not clean_text:
        return []
    raw_sentences = [s.strip() for s in re.findall(r"[^。！？!?；;]+[。！？!?；;]?", clean_text) if s.strip()]
    if not raw_sentences:
        return [clean_text]

    chunks: List[str] = []
    buf = ""
    for sent in raw_sentences:
        if len(sent) > max_len + 24:
            # 极罕见超长无句号文本才按逗号温和切分
            if buf:
                chunks.append(buf)
                buf = ""
            sub_parts = re.findall(r"[^，、,]+[，、,]?", sent)
            sub_buf = ""
            for sp in sub_parts:
                if len(sub_buf) + len(sp) <= max_len or not sub_buf:
                    sub_buf += sp
                else:
                    chunks.append(sub_buf.strip())
                    sub_buf = sp
            if sub_buf.strip():
                chunks.append(sub_buf.strip())
            continue

        if not buf:
            buf = sent
        elif len(buf) + len(sent) <= max_len:
            buf += sent
        else:
            chunks.append(buf)
            buf = sent
    if buf:
        chunks.append(buf)

    # 极短尾巴合并到前一段，避免末尾蹦出零碎几个字
    if len(chunks) >= 2 and len(chunks[-1]) <= 12 and len(chunks[-2]) + len(chunks[-1]) <= max_len + 20:
        chunks[-2] = chunks[-2] + chunks[-1]
        chunks.pop()
    return chunks


# 确定性高频同音/谐音专名纠偏表（仅针对日志真实踩坑且极具特征的词条）
_ASR_REPLACEMENTS = (
    ("西点小缩", "起点小说"),
    ("西点小说", "起点小说"),
    ("起点小缩", "起点小说"),
    ("卧的文档", "Word文档"),
    ("卧的", "Word"),
    ("南京邮件大学", "南京邮电大学"),
    ("见面女", "Gemini"),
    ("杰米尼", "Gemini"),
    ("夜面", "页面"),
    ("项面", "页面"),
    ("像面", "页面"),
    ("相面", "页面"),
    ("1面上", "页面上"),
    ("一面上", "页面上"),
    ("叶面上", "页面上"),
    ("夜面上", "页面上"),
    ("电汗", "点开"),
    ("王人使用电脑", "盲人使用电脑"),
    ("洛月余晖", "落月余辉"),
    ("洛月余辉", "落月余辉"),
    ("路由于归", "落月余辉"),
    ("落月余晖", "落月余辉"),
    ("于归的", "余辉的"),
    ("System Small", "systemo"),
    ("system small", "systemo"),
)
_ASR_REGEX_REPLACEMENTS = (
    (re.compile(r"(?<![A-Za-z])jammy(?![A-Za-z])", re.IGNORECASE), "Gemini"),
    (re.compile(r"(?<![A-Za-z])jamini(?![A-Za-z])", re.IGNORECASE), "Gemini"),
    (re.compile(r"(?<![A-Za-z])geminy(?![A-Za-z])", re.IGNORECASE), "Gemini"),
    (re.compile(r"(?<![A-Za-z])system\s*small(?![A-Za-z])", re.IGNORECASE), "systemo"),
    # 清除 Whisper 句尾静音抽风连续重复词（如 “盲人怎么使用电脑，智商，智商，智商×8”）
    (re.compile(r"(?:[，,\s]+([\u4e00-\u9fffA-Za-z0-9]{1,4}))(?:\s*[，,]+\s*\1){2,}[，,。！？\s]*$"), ""),
    (re.compile(r"([\u4e00-\u9fff]{1,3})(?:\1){3,}[，,。！？\s]*$"), ""),
)


def _postprocess_asr_text(text: str) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    for src, dst in _ASR_REPLACEMENTS:
        if src in s:
            s = s.replace(src, dst)
    for pat, dst in _ASR_REGEX_REPLACEMENTS:
        s = pat.sub(dst, s)
    return s


def _is_sis_unsubscribed(exc: Exception) -> bool:
    """判断华为云 SIS 是否因未在控制台开通服务返回 SIS.0004。"""
    resp = getattr(exc, "response", None)
    body = ""
    if resp is not None:
        try:
            body = resp.text or ""
        except Exception:
            body = ""
    combined = f"{exc} {body}".lower()
    return ("sis.0004" in combined) or ("not subscribe" in combined)


def _encode_wav_bytes(samples: np.ndarray, sample_rate: int = 16000) -> bytes:
    pcm16 = np.clip(samples * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _decode_audio_to_mono_f32(audio_bytes: bytes, target_sr: int = 44100) -> np.ndarray:
    """用 PyAV 纯内存解码 MP3/WAV 字节流为目标采样率单声道 float32，零临时文件。"""
    container = av.open(io.BytesIO(audio_bytes))
    resampler = av.AudioResampler(format="flt", layout="mono", rate=target_sr)
    chunks: List[np.ndarray] = []
    for frame in container.decode(audio=0):
        for resampled in resampler.resample(frame):
            arr = resampled.to_ndarray()
            if arr.ndim > 1:
                arr = arr[0]
            chunks.append(arr.astype(np.float32, copy=False))
    for resampled in resampler.resample(None):
        arr = resampled.to_ndarray()
        if arr.ndim > 1:
            arr = arr[0]
        chunks.append(arr.astype(np.float32, copy=False))
    container.close()
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks)


def apply_binaural_pan(mono: np.ndarray, pan: float, sr: int = 44100) -> np.ndarray:
    """双耳立体声方位感：等功率声道分配 + 微秒级双耳时间差 (ITD <= 0.32ms)。"""
    pan = float(np.clip(pan, -1.0, 1.0))
    angle = (pan + 1.0) * (np.pi / 4.0)
    left = mono * np.cos(angle)
    right = mono * np.sin(angle)

    # 极轻微双耳时间差，佩戴耳机时空间方位感更自然
    delay_samples = int(abs(pan) * 0.00032 * sr)
    if delay_samples > 0 and len(mono) > delay_samples:
        if pan < 0:
            # 偏左耳：右耳延迟数采样
            right = np.concatenate([np.zeros(delay_samples, dtype=np.float32), right[:-delay_samples]])
        else:
            # 偏右耳：左耳延迟数采样
            left = np.concatenate([np.zeros(delay_samples, dtype=np.float32), left[:-delay_samples]])

    return np.column_stack((left, right)).astype(np.float32)


class MicRecorder:
    """低延迟按住说话录音器（16kHz 单声道，支持同时推流至华为云 RASR 实时识别）。"""

    def __init__(self, event_bus: EventBus, sample_rate: int = 16000) -> None:
        self.bus = event_bus
        self.sr = sample_rate
        self._lock = threading.Lock()
        self._frames: List[np.ndarray] = []
        self._stream: Optional[sd.InputStream] = None
        self._recording = False
        self._on_chunk: Optional[Callable[[np.ndarray], None]] = None

    @property
    def is_recording(self) -> bool:
        return self._recording

    def start(self, on_chunk: Optional[Callable[[np.ndarray], None]] = None) -> bool:
        with self._lock:
            if self._recording:
                return True
            self._frames = []
            self._on_chunk = on_chunk
            try:
                self._stream = sd.InputStream(
                    samplerate=self.sr,
                    channels=1,
                    dtype="float32",
                    blocksize=512,
                    callback=self._callback,
                )
                self._stream.start()
                self._recording = True
                return True
            except Exception as exc:
                logger.error("麦克风打开失败: %s", exc)
                self._stream = None
                self._recording = False
                self._on_chunk = None
                return False

    def _callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        if not self._recording:
            return
        chunk = indata[:, 0].copy()
        self._frames.append(chunk)
        cb = self._on_chunk
        if cb is not None:
            try:
                cb(chunk)
            except Exception:
                pass
        rms = float(np.sqrt(np.mean(chunk * chunk)))
        if rms > 0.003:
            self.bus.emit("mic_level", rms=round(min(rms * 5.0, 1.0), 3))

    def stop(self) -> Tuple[np.ndarray, float]:
        """停止录音，返回 (float32 一维音频数组, 时长秒数)。"""
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
            self._on_chunk = None
            frames = list(self._frames)
            self._frames = []

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

        if not frames:
            return np.zeros(0, dtype=np.float32), 0.0
        audio = np.concatenate(frames)
        duration = len(audio) / float(self.sr)
        return audio, duration


class SpeechRecognizer:
    """语音识别统一接口：优先华为云实时流式 RASR + 热词表 -> 短语音 /short-audio -> 本机 Faster-Whisper 备胎。"""

    def __init__(self, cfg: AppConfig, event_bus: EventBus, sis_client: Optional[HuaweiSISClient] = None) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.sis = sis_client or HuaweiSISClient(cfg)
        self._whisper_model = None
        self._whisper_lock = threading.Lock()
        self._active_backend = "pending"
        self._warmup_error: Optional[str] = None
        self._sis_asr_disabled = False

    @property
    def active_backend(self) -> str:
        return self._active_backend

    def status_label(self) -> str:
        if self.use_huawei_sis():
            return "华为云实时流式识别"
        dev = getattr(self, "_whisper_device", "cuda" if self._active_backend.endswith("cuda") else "cpu")
        return "本地显卡极速听写" if dev == "cuda" else "本地快速听写"

    def use_huawei_sis(self) -> bool:
        if self._sis_asr_disabled:
            return False
        pref = str(self.cfg.get("asr.provider", "huawei_sis")).lower()
        if pref in ("auto", "huawei_sis"):
            return self.cfg.has_huawei_cloud_auth
        return False

    def start_realtime_stream(self, on_interim: Optional[Callable[[str], None]] = None) -> Optional[RealtimeASRStream]:
        if not self.use_huawei_sis():
            return None
        stream = self.sis.create_asr_stream(on_interim=on_interim)
        stream.start()
        return stream

    def warmup_async(self) -> None:
        if self.use_huawei_sis():
            self._active_backend = "huawei_rasr"
            self.bus.emit("engine_status", asr=self.status_label())
            self.sis.ensure_vocabulary_async()
            # 在后台静默预热本地备用模型，绝不覆盖主界面华为云标识！
            threading.Thread(
                target=self._ensure_whisper_loaded,
                args=(True,),
                name="shengban-whisper-prewarm",
                daemon=True,
            ).start()
            return
        threading.Thread(target=self._ensure_whisper_loaded, name="shengban-whisper-warmup", daemon=True).start()

    def unload(self) -> None:
        """退出时主动释放 GPU/CUDA 模型句柄，避免进程析构期 C++ DLL 卸载顺序冲突。"""
        with self._whisper_lock:
            self._whisper_model = None
        import gc
        gc.collect()

    def _ensure_whisper_loaded(self, silent_prewarm: bool = False):
        with self._whisper_lock:
            if self._whisper_model is not None:
                return self._whisper_model

            _register_cuda_dll_dirs()
            from faster_whisper import WhisperModel
            import ctranslate2

            pref_model = str(self.cfg.get("asr.whisper_model", "large-v3-turbo"))
            pref_dev = str(self.cfg.get("asr.whisper_device", "auto")).lower()

            model_candidates: List[str] = [pref_model]
            if pref_model != "small":
                model_candidates.append("small")

            device_candidates: List[Tuple[str, str]] = []
            if pref_dev in ("auto", "cuda") and ctranslate2.get_cuda_device_count() > 0:
                device_candidates.append(("cuda", "float16"))
            device_candidates.append(("cpu", "int8"))

            cuda_runtime_broken = False
            for model_size in model_candidates:
                for dev, ctype in device_candidates:
                    if dev == "cuda" and cuda_runtime_broken:
                        continue
                    # 避免纯 CPU 硬跑大模型太慢：若回退到 CPU 且备选里有 small，优先跳过 large-v3-turbo-cpu
                    if dev == "cpu" and model_size != "small" and "small" in model_candidates:
                        continue
                    try:
                        logger.info("正在加载本机语音识别模型 faster-whisper (%s, %s/%s)...", model_size, dev, ctype)
                        if not silent_prewarm:
                            self.bus.emit("engine_status", asr=f"加载本地识别 ({dev.upper()})")
                        try:
                            model = WhisperModel(model_size, device=dev, compute_type=ctype, local_files_only=True)
                        except Exception:
                            # 首次拉取大模型权重优先尝试国内 HuggingFace 镜像提速，失败自动切回官方源
                            prev_hf = os.environ.get("HF_ENDPOINT")
                            try:
                                if not prev_hf:
                                    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
                                model = WhisperModel(model_size, device=dev, compute_type=ctype)
                            except Exception:
                                if prev_hf is None:
                                    os.environ.pop("HF_ENDPOINT", None)
                                else:
                                    os.environ["HF_ENDPOINT"] = prev_hf
                                model = WhisperModel(model_size, device=dev, compute_type=ctype)
                        # 用一段静音做轻量验证，防止 CUDA 缺 cuDNN 运行时报错
                        if dev == "cuda":
                            dummy = np.zeros(8000, dtype=np.float32)
                            segs, _ = model.transcribe(dummy, language="zh", beam_size=1)
                            list(segs)
                        self._whisper_model = model
                        self._whisper_device = dev
                        if not silent_prewarm or not self.use_huawei_sis():
                            self._active_backend = f"faster_whisper_{dev}"
                            label = "本地显卡极速听写" if dev == "cuda" else "本地快速听写"
                            self.bus.emit("engine_status", asr=label)
                            logger.info("语音识别就绪: 本机极速听写 (%s, %s)", model_size, "RTX GPU" if dev == "cuda" else "CPU")
                        else:
                            logger.info("本地备用识别已静默预热 (%s, RTX GPU)，主通道保持华为云实时识别", model_size)
                        return model
                    except Exception as exc:
                        logger.warning("faster-whisper (%s, %s/%s) 不可用，自动尝试下一种方案: %s", model_size, dev, ctype, exc)
                        if dev == "cuda" and any(name in str(exc).lower() for name in ("cublas64_12.dll", "cudnn64_9.dll")):
                            cuda_runtime_broken = True
                        self._warmup_error = str(exc)

            self._active_backend = "unavailable"
            self.bus.emit("engine_status", asr="识别未就绪")
            return None

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000, realtime_text: str = "") -> str:
        if audio is None or len(audio) < int(sample_rate * 0.2):
            return ""
        peak = float(np.max(np.abs(audio)))
        dur = len(audio) / float(sample_rate)
        if peak < 0.0007:
            logger.info("录音音量过低（时长=%.2fs, 峰值=%.4f），请靠近麦克风或调高系统麦克风增益", dur, peak)
            return ""

        rt_clean = _postprocess_asr_text(strip_emoji(realtime_text or "").strip())
        if rt_clean:
            self._active_backend = "huawei_rasr"
            self.bus.emit("engine_status", asr=self.status_label())
            logger.info("语音听写结果: %r (时长=%.2fs, 原始峰值=%.4f, 引擎=huawei_rasr)", rt_clean, dur, peak)
            return rt_clean

        # 去直流偏移并做柔和自动增益归一化，确保电容麦/耳麦切换时轻声也能稳定听写
        work_audio = audio.astype(np.float32, copy=True)
        work_audio -= float(np.mean(work_audio))
        norm_peak = float(np.max(np.abs(work_audio)))
        if norm_peak < 0.0005:
            return ""
        target_peak = 0.72
        gain = min(target_peak / norm_peak, 32.0)
        work_audio = np.clip(work_audio * gain, -1.0, 1.0)

        text = ""
        if self.use_huawei_sis():
            try:
                text = self._transcribe_huawei_sis(work_audio, sample_rate)
                self._active_backend = "huawei_sis"
            except Exception as exc:
                if _is_sis_unsubscribed(exc):
                    self._sis_asr_disabled = True
                    logger.info("华为云 SIS 语音识别尚未在控制台开通（SIS.0004），本次会话自动切回本机识别")
                else:
                    logger.warning("华为云 SIS 短语音识别失败，临时切回本机 Whisper: %s", exc)

        if not text:
            text = self._transcribe_whisper(work_audio, sample_rate)

        text = _postprocess_asr_text(text)
        logger.info("语音听写结果: %r (时长=%.2fs, 原始峰值=%.4f, 引擎=%s)", text, dur, peak, self._active_backend)
        return text

    def _transcribe_huawei_sis(self, audio: np.ndarray, sample_rate: int) -> str:
        wav_bytes = _encode_wav_bytes(audio, sample_rate)
        txt = self.sis.recognize_short_wav_bytes(wav_bytes)
        self._active_backend = "huawei_sis"
        return txt

    def _transcribe_whisper(self, audio: np.ndarray, sample_rate: int) -> str:
        model = self._ensure_whisper_loaded()
        if model is None:
            return ""
        self._active_backend = f"faster_whisper_{getattr(self, '_whisper_device', 'cpu')}"
        prompt = str(self.cfg.get("asr.initial_prompt", ""))
        beam = 3 if getattr(self, "_whisper_device", "cpu") == "cuda" else 2
        # 按住说话本身已手动划定起止点，开启防重复惩罚与静音幻觉抑制，彻底消灭句尾连读抽风
        segments, _ = model.transcribe(
            audio,
            language="zh",
            beam_size=beam,
            temperature=0.0,
            repetition_penalty=1.25,
            no_repeat_ngram_size=3,
            vad_filter=False,
            no_speech_threshold=0.75,
            hallucination_silence_threshold=0.6,
            condition_on_previous_text=False,
            initial_prompt=prompt,
        )
        text = "".join(seg.text for seg in segments).strip()
        text = text.lstrip("※•·-— ")
        # 简繁统一清洗
        try:
            import zhconv
            text = zhconv.convert(text, "zh-cn")
        except Exception:
            pass
        return strip_emoji(text)


_EDGE_VOICE_PRESETS: Dict[str, Tuple[str, str]] = {
    "晓晓": ("zh-CN-XiaoxiaoNeural", "温柔自然的晓晓女声"),
    "晓伊": ("zh-CN-XiaoyiNeural", "轻快清亮的晓伊女声"),
    "云希": ("zh-CN-YunxiNeural", "温和阳光的云希男声"),
    "云健": ("zh-CN-YunjianNeural", "沉稳大气的云健男声"),
}


class SpeechSynthesizer:
    """语音播报统一接口：默认自然女声 Edge-TTS（离线保底 SAPI5，可选切换华为云 SIS）。"""

    MIN_RATE_PCT = -30
    MAX_RATE_PCT = 50

    def __init__(
        self,
        cfg: AppConfig,
        audio_engine: AudioEngine,
        event_bus: EventBus,
        sis_client: Optional[HuaweiSISClient] = None,
    ) -> None:
        self.cfg = cfg
        self.audio = audio_engine
        self.bus = event_bus
        self.sis = sis_client or HuaweiSISClient(cfg)
        initial_rate = int(cfg.get("audio.speech_rate_pct", 2))
        self.rate_pct = int(np.clip(initial_rate, self.MIN_RATE_PCT, self.MAX_RATE_PCT))
        self.pan_strength: float = float(cfg.get("audio.stereo_pan_strength", 0.62))
        self.huawei_property: str = str(cfg.get("tts.huawei_property", "chinese_huaxiaomei_common") or "chinese_huaxiaomei_common")
        self.edge_voice: str = str(cfg.get("tts.edge_voice", "zh-CN-XiaoxiaoNeural") or "zh-CN-XiaoxiaoNeural")
        self._sis_tts_disabled = False
        self._edge_blocked = False
        self._edge_proxy_pref = "unset"
        self._active_backend = "huawei_rtts" if self.use_huawei_sis() else "edge_tts"

        self._tts_queue: queue.Queue = queue.Queue()
        # 只在播报线程读写，缓存单声道 PCM，播放时再应用左右方位。
        self._speech_cache: OrderedDict[tuple, tuple[np.ndarray, str]] = OrderedDict()
        self._stop_worker = threading.Event()
        self._worker_thread = threading.Thread(
            target=self._speech_worker_loop,
            name="shengban-tts-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def use_huawei_sis(self) -> bool:
        if self._sis_tts_disabled:
            return False
        pref = str(self.cfg.get("tts.provider", "edge_tts")).lower()
        return pref in ("auto", "huawei_sis") and self.cfg.has_huawei_cloud_auth

    def voice_display_name(self) -> str:
        if self.use_huawei_sis():
            if self.sis.active_cloned_voice:
                return f"复刻音色·{self.sis.active_cloned_voice}"
            for label, (prop, _) in VOICE_PRESETS.items():
                if prop == self.huawei_property:
                    return label
            return self.huawei_property
        for label, (vcode, _) in _EDGE_VOICE_PRESETS.items():
            if vcode == self.edge_voice:
                return label
        return "晓晓"

    def status_label(self) -> str:
        if self.use_huawei_sis():
            if self.sis.active_cloned_voice:
                return f"华为云声音复刻 · {self.sis.active_cloned_voice}"
            return f"华为云大模型实时语音 · {self.voice_display_name()}"
        if self._active_backend == "edge_tts":
            for label, (_vcode, desc) in _EDGE_VOICE_PRESETS.items():
                if _vcode == self.edge_voice:
                    return desc
            return "温柔自然的晓晓女声"
        return "系统本地语音"

    def switch_voice(self, target_query: str) -> Dict[str, Any]:
        q = strip_emoji(target_query or "").strip()
        ql = q.lower()

        if not self.use_huawei_sis():
            for label, (vcode, desc) in _EDGE_VOICE_PRESETS.items():
                if label in q or vcode.lower() in ql:
                    self.edge_voice = vcode
                    self.bus.emit("engine_status", tts=self.status_label())
                    return {
                        "ok": True,
                        "edge_voice": vcode,
                        "voice": label,
                        "verified_evidence": {"edge_voice": vcode, "label": label},
                        "summary": f"好嘞，已经给你换成{desc}啦，听着还顺耳不？",
                    }
            if "男声" in q:
                self.edge_voice = "zh-CN-YunxiNeural"
                self.bus.emit("engine_status", tts=self.status_label())
                return {"ok": True, "edge_voice": self.edge_voice, "summary": "好嘞，已经给你换成温和阳光的云希男声啦！"}
            if "女声" in q:
                self.edge_voice = "zh-CN-XiaoxiaoNeural"
                self.bus.emit("engine_status", tts=self.status_label())
                return {"ok": True, "edge_voice": self.edge_voice, "summary": "好嘞，已经换回你熟悉的晓晓温柔女声啦！"}
            if "复刻" not in q:
                return {
                    "ok": False,
                    "error": "没太听清你想换哪个声音，现在可以直接换温柔女声晓晓、轻快女声晓伊，或者云希、云健男声，你想听哪一个？",
                }

        # 若启用了华为云 SIS，再查预置华为大模型真人音色
        for label, (prop, desc) in VOICE_PRESETS.items():
            if label in q or prop.lower() in ql:
                self.sis._active_cloned_voice = ""
                self.huawei_property = prop
                self.bus.emit("engine_status", tts=self.status_label())
                return {
                    "ok": True,
                    "property": prop,
                    "voice": label,
                    "verified_evidence": {"huawei_property": prop, "label": label},
                    "summary": f"好嘞，我已经换成华为云的{desc}跟你说话啦！",
                }
        if "男声" in q:
            self.sis._active_cloned_voice = ""
            self.huawei_property = "chinese_huaxiaofei_common"
            self.bus.emit("engine_status", tts=self.status_label())
            return {"ok": True, "property": self.huawei_property, "summary": "已经换成华为云的朝气男声华小飞啦！"}
        if "女声" in q:
            self.sis._active_cloned_voice = ""
            self.huawei_property = "chinese_huaxiaomei_common"
            self.bus.emit("engine_status", tts=self.status_label())
            return {"ok": True, "property": self.huawei_property, "summary": "已经换回温柔的华小美大模型女声啦！"}

        # 检查上海一已注册的声音复刻音色
        vcs = self.sis.vcs_list_voices()
        if vcs.get("ok"):
            names = vcs.get("voice_names") or []
            hit = next((n for n in names if n.lower() in ql or ql in n.lower()), None)
            if hit:
                self.sis._active_cloned_voice = hit
                self.bus.emit("engine_status", tts=self.status_label())
                return {"ok": True, "cloned_voice": hit, "summary": f"已经切到你的专属复刻音色「{hit}」啦！"}
        elif vcs.get("not_subscribed_east") and "复刻" in q:
            return {"ok": False, "error": vcs["error"]}

        opts = "、".join(VOICE_PRESETS.keys())
        return {
            "ok": False,
            "error": f"没认出你想换哪个音色，可以直接选：{opts}，你想用哪一个？",
        }

    def adjust_rate(self, delta: int) -> int:
        return self.set_rate(self.rate_pct + delta)

    def set_rate(self, rate_pct: int) -> int:
        self.rate_pct = int(np.clip(rate_pct, self.MIN_RATE_PCT, self.MAX_RATE_PCT))
        self.bus.emit("speech_rate", rate_pct=self.rate_pct)
        return self.rate_pct

    def x_ratio_to_pan(self, x_ratio: Optional[float]) -> float:
        """将屏幕横向归一化位置 [0.0=最左 .. 0.5=居中 .. 1.0=最右] 映射为柔和双耳声场偏移。"""
        if x_ratio is None:
            return 0.0
        centered = (float(np.clip(x_ratio, 0.0, 1.0)) - 0.5) * 2.0
        return float(centered * self.pan_strength)

    def flush_and_stop(self) -> int:
        """仅由用户主动打断（Esc / 按空格开口 / 喊停）调用：毫秒清空待播队列并截断当前语音。"""
        while True:
            try:
                item = self._tts_queue.get_nowait()
                done_ev = item.get("done_event")
                if done_ev is not None:
                    done_ev.set()
            except queue.Empty:
                break
        return self.audio.stop_speech()

    def speak(
        self,
        text: str | list[str],
        x_ratio: Optional[float] = None,
        pan: Optional[float] = None,
        interrupt: bool = False,
        block: bool = False,
        is_reply: bool = False,
    ) -> bool:
        parts = text if isinstance(text, list) else [text]
        clean_parts = [clean for part in parts if (clean := _clean_for_speech(part))]
        clauses = [clause for part in clean_parts for clause in _split_speech_clauses(part)]
        if not clauses:
            return False
        if interrupt:
            self.flush_and_stop()
        gen = self.audio.speech_generation
        final_pan = pan if pan is not None else self.x_ratio_to_pan(x_ratio)
        done_event = threading.Event() if block else None
        job = {
            "full_text": "".join(clean_parts),
            "clauses": clauses,
            "pan": final_pan,
            "generation": gen,
            "is_reply": is_reply,
            "done_event": done_event,
            "all_clauses_queued": False,
        }
        self._tts_queue.put(job)
        if done_event is None:
            return True
        if not done_event.wait(timeout=120.0) or not job["all_clauses_queued"]:
            return False
        if gen != self.audio.speech_generation:
            return False
        self.audio.wait_until_speech_done(timeout=120.0)
        return gen == self.audio.speech_generation and not self.audio.is_speaking

    def speak_async(
        self,
        text: str,
        x_ratio: Optional[float] = None,
        pan: Optional[float] = None,
        interrupt: bool = False,
        is_reply: bool = False,
    ) -> None:
        """将语音放入独立顺序播报队列（非阻塞返回，后台逐句念完，绝不被下一条内部播报腰斩）。"""
        self.speak(
            text=text,
            x_ratio=x_ratio,
            pan=pan,
            interrupt=interrupt,
            block=False,
            is_reply=is_reply,
        )

    def _speech_worker_loop(self) -> None:
        while not self._stop_worker.is_set():
            try:
                job = self._tts_queue.get(timeout=0.3)
            except queue.Empty:
                continue
            done_ev = job.get("done_event")
            try:
                gen = int(job["generation"])
                if gen != self.audio.speech_generation:
                    continue
                full_text = str(job["full_text"])
                clauses: List[str] = list(job["clauses"])
                final_pan = float(job["pan"])
                is_reply = bool(job["is_reply"])

                self.bus.emit("speech_text", text=full_text, pan=round(final_pan, 2))
                merged_chunks: List[np.ndarray] = []
                queued_clauses = 0

                for clause in clauses:
                    if gen != self.audio.speech_generation or self._stop_worker.is_set():
                        break
                    t_syn = time.monotonic()
                    use_sis = self.use_huawei_sis()
                    cloned_voice = self.sis.active_cloned_voice
                    cache_key = (
                        clause, self.audio.sr, self.rate_pct, self.edge_voice,
                        self.cfg.get("tts.provider", "edge_tts"),
                        use_sis, self.huawei_property, cloned_voice,
                    )
                    cached = self._speech_cache.get(cache_key)
                    used_streamed = False
                    if cached is None and use_sis and not cloned_voice:
                        try:
                            first_chunk_logged = False
                            mono_chunks: List[np.ndarray] = []
                            def _on_chunk(mono_chunk: np.ndarray) -> None:
                                nonlocal first_chunk_logged
                                if gen != self.audio.speech_generation or self._stop_worker.is_set():
                                    return
                                stereo = apply_binaural_pan(mono_chunk, pan=final_pan, sr=self.audio.sr)
                                ok = self.audio.enqueue_speech_pcm(
                                    stereo,
                                    text=clause if not first_chunk_logged else "",
                                    pan=final_pan,
                                    expected_generation=gen,
                                    record_history=(not first_chunk_logged),
                                    is_reply=(is_reply and len(clauses) == 1 and not first_chunk_logged),
                                )
                                if ok:
                                    merged_chunks.append(stereo)
                                    if len(clause) <= 80:
                                        mono_chunks.append(mono_chunk)
                                    first_chunk_logged = True

                            self.sis.stream_rtts_pcm(
                                text=clause,
                                property_name=self.huawei_property,
                                rate_pct=self.rate_pct,
                                target_sr=self.audio.sr,
                                on_pcm_chunk=_on_chunk,
                            )
                            self._active_backend = "huawei_rtts"
                            used_streamed = first_chunk_logged
                            if mono_chunks and gen == self.audio.speech_generation:
                                self._cache_speech(cache_key, np.concatenate(mono_chunks))
                            logger.info(
                                "语音合成完成 [华为云 RTTS · %s] 耗时=%.2fs 字数=%d",
                                self.voice_display_name(),
                                time.monotonic() - t_syn,
                                len(clause),
                            )
                        except Exception as exc:
                            logger.warning("华为云 RTTS 流式合成异常，平滑转华为云短合成/保底: %s", exc)

                    if not used_streamed:
                        ok = False
                        if cached is None:
                            mono = self._synthesize_mono(clause)
                        else:
                            mono, self._active_backend = cached
                            self._speech_cache.move_to_end(cache_key)
                        if gen != self.audio.speech_generation:
                            break
                        if mono is not None and len(mono) > 0:
                            stereo = apply_binaural_pan(mono, pan=final_pan, sr=self.audio.sr)
                            ok = self.audio.enqueue_speech_pcm(
                                stereo,
                                text=clause,
                                pan=final_pan,
                                expected_generation=gen,
                                record_history=True,
                                is_reply=(is_reply and len(clauses) == 1),
                            )
                            if ok:
                                merged_chunks.append(stereo)
                                if cached is None:
                                    self._cache_speech(cache_key, mono)
                            logger.info(
                                "语音%s [%s] 耗时=%.2fs 字数=%d",
                                "缓存命中" if cached is not None else "合成完成",
                                self._active_backend,
                                time.monotonic() - t_syn,
                                len(clause),
                            )
                        if ok:
                            queued_clauses += 1
                    else:
                        queued_clauses += 1

                job["all_clauses_queued"] = queued_clauses == len(clauses)
                if is_reply and len(clauses) > 1 and merged_chunks and gen == self.audio.speech_generation:
                    self.audio.set_last_reply(full_text, final_pan, merged_chunks)
                self.bus.emit("engine_status", tts=self.status_label())
            except Exception as exc:
                logger.error("顺序语音队列合成失败: %s", exc)
            finally:
                if done_ev is not None:
                    done_ev.set()

    def _cache_speech(self, key: tuple, pcm: np.ndarray) -> None:
        if self.rate_pct != key[2] or len(key[0]) > 80 or len(pcm) > 10 * self.audio.sr:
            return
        self._speech_cache[key] = (pcm, self._active_backend)
        if len(self._speech_cache) > 24:
            self._speech_cache.popitem(last=False)

    def stop(self) -> None:
        self._stop_worker.set()
        self.flush_and_stop()

    def _synthesize_mono(self, text: str) -> np.ndarray:
        if self.use_huawei_sis():
            try:
                audio_bytes = self._tts_huawei_sis(text)
                if audio_bytes:
                    self._active_backend = "huawei_vcs" if self.sis.active_cloned_voice else "huawei_tts"
                    pcm = _decode_audio_to_mono_f32(audio_bytes, target_sr=self.audio.sr)
                    return normalize_speech_pcm(pcm)
            except Exception as exc:
                if _is_sis_unsubscribed(exc):
                    self._sis_tts_disabled = True
                    logger.info("华为云 SIS 语音合成尚未在控制台开通（SIS.0004），自动切回备用女声")
                else:
                    logger.warning("华为云 SIS 短合成异常，本次临时降级备用音色: %s", exc)

        pref = str(self.cfg.get("tts.provider", "huawei_sis")).lower()
        if pref != "sapi" and not self._edge_blocked:
            try:
                audio_bytes = self._tts_edge(text)
                if audio_bytes:
                    self._active_backend = "edge_tts"
                    return _decode_audio_to_mono_f32(audio_bytes, target_sr=self.audio.sr)
            except Exception as exc:
                if "403" in str(exc) or "401" in str(exc):
                    self._edge_blocked = True
                    logger.info("Edge-TTS 直连与代理通道均受限，本次会话已切换为本机离线语音 (SAPI5)")
                else:
                    logger.warning("Edge-TTS 合成失败（可能离线），回退 Windows 本地语音: %s", exc)

        audio_bytes = self._tts_sapi(text)
        self._active_backend = "sapi"
        return _decode_audio_to_mono_f32(audio_bytes, target_sr=self.audio.sr)

    def _tts_huawei_sis(self, text: str) -> bytes:
        if self.sis.active_cloned_voice:
            return self.sis.vcs_synthesize_wav(text, self.sis.active_cloned_voice, rate_pct=self.rate_pct)
        return self.sis.synthesize_http_tts_wav(text, property_name=self.huawei_property, rate_pct=self.rate_pct)

    def _tts_edge(self, text: str) -> bytes:
        voice = self.edge_voice or str(self.cfg.get("tts.edge_voice", "zh-CN-XiaoxiaoNeural"))
        sign = "+" if self.rate_pct >= 0 else ""
        rate_str = f"{sign}{self.rate_pct}%"

        proxies = urllib.request.getproxies()
        sys_proxy = proxies.get("https") or proxies.get("http") or None
        candidates: List[Optional[str]] = []
        if self._edge_proxy_pref != "unset":
            candidates.append(self._edge_proxy_pref)
        for p in (None, sys_proxy):
            if p not in candidates:
                candidates.append(p)

        async def _try_once(proxy_url: Optional[str]) -> bytes:
            comm = edge_tts.Communicate(
                text=text,
                voice=voice,
                rate=rate_str,
                proxy=proxy_url,
                connect_timeout=4,
                receive_timeout=10,
            )
            buf = io.BytesIO()
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    buf.write(chunk["data"])
            return buf.getvalue()

        async def _run_all() -> bytes:
            # 首次未定通道且同时存在直连与系统代理时，并发竞速锁定更快的那一条，避免先白等慢通道超时！
            if self._edge_proxy_pref == "unset" and len(candidates) >= 2:
                tasks = {asyncio.create_task(_try_once(p)): p for p in candidates}
                pending = set(tasks.keys())
                last_exc: Optional[Exception] = None
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    for t in done:
                        p = tasks[t]
                        try:
                            data = t.result()
                            if data:
                                self._edge_proxy_pref = p
                                for rest in pending:
                                    rest.cancel()
                                return data
                        except Exception as exc:
                            last_exc = exc
                if last_exc is not None:
                    raise last_exc
                return b""

            last_exc = None
            for proxy_url in candidates:
                try:
                    data = await _try_once(proxy_url)
                    if data:
                        self._edge_proxy_pref = proxy_url
                        return data
                except Exception as exc:
                    last_exc = exc
            if last_exc is not None:
                raise last_exc
            return b""

        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if in_running_loop:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, _run_all()).result(timeout=20)

        return asyncio.run(_run_all())

    def _tts_sapi(self, text: str) -> bytes:
        """纯离线兜底：Windows SAPI5 合成到临时内存 WAV。"""
        import os
        import tempfile
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            # 自动优选系统中文语音包（如 Microsoft Huihui / Yaoyao）
            try:
                voices = voice.GetVoices()
                for i in range(voices.Count):
                    v = voices.Item(i)
                    desc = str(v.GetDescription())
                    if any(k in desc for k in ("Chinese", "Huihui", "Yaoyao", "Kangkang", "Xiaoxiao", "中文")):
                        voice.Voice = v
                        break
            except Exception:
                pass
            voice.Rate = int(np.clip(self.rate_pct // 10, -5, 6))
            stream = win32com.client.Dispatch("SAPI.SpFileStream")
            stream.Open(tmp_path, 3, False)
            voice.AudioOutputStream = stream
            voice.Speak(text)
            stream.Close()
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            pythoncom.CoUninitialize()
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
