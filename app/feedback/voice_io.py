"""语音收发与双轨引擎（麦克风录音 + 华为云 SIS / 本机 Faster-Whisper + Edge-TTS 双耳立体声）。"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import threading
import urllib.request
import wave
from typing import List, Optional, Tuple

import av
import edge_tts
import numpy as np
import requests
import sounddevice as sd

from app.config import AppConfig
from app.events import EventBus, strip_emoji
from app.feedback.audio_engine import AudioEngine
from app.feedback.huawei_signer import sign_huawei_request

logger = logging.getLogger("shengban.voice")

_RE_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_RE_MD_STYLE = re.compile(r"[`*_~#]+")
_RE_BULLET = re.compile(r"(?m)^\s*[-*•·]\s+")
_RE_MULTI_PUNCT = re.compile(r"([，。！？；])\1+")


def _clean_for_speech(text: str) -> str:
    """将文本清洗为适合自然人声口语朗读的句子：剔除网址、Markdown 符号与生硬标点。"""
    s = strip_emoji(text or "")
    s = _RE_MD_LINK.sub(r"\1", s)
    s = _RE_URL.sub("", s)
    s = _RE_BULLET.sub("", s)
    s = _RE_MD_STYLE.sub("", s)
    s = s.replace("【", "").replace("】", "，")
    s = s.replace("[", "").replace("]", "")
    s = re.sub(r"\r?\n+", "。", s)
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
    """低延迟按住说话录音器（16kHz 单声道）。"""

    def __init__(self, event_bus: EventBus, sample_rate: int = 16000) -> None:
        self.bus = event_bus
        self.sr = sample_rate
        self._lock = threading.Lock()
        self._frames: List[np.ndarray] = []
        self._stream: Optional[sd.InputStream] = None
        self._recording = False

    @property
    def is_recording(self) -> bool:
        return self._recording

    def start(self) -> bool:
        with self._lock:
            if self._recording:
                return True
            self._frames = []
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
                return False

    def _callback(self, indata: np.ndarray, frames: int, time_info, status) -> None:
        if not self._recording:
            return
        chunk = indata[:, 0].copy()
        self._frames.append(chunk)
        rms = float(np.sqrt(np.mean(chunk * chunk)))
        if rms > 0.003:
            self.bus.emit("mic_level", rms=round(min(rms * 5.0, 1.0), 3))

    def stop(self) -> Tuple[np.ndarray, float]:
        """停止录音，返回 (float32 一维音频数组, 时长秒数)。"""
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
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
    """语音识别统一接口：优先华为云 SIS（配置 AK/SK 后），否则自动走本机 Faster-Whisper。"""

    def __init__(self, cfg: AppConfig, event_bus: EventBus) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self._whisper_model = None
        self._whisper_lock = threading.Lock()
        self._active_backend = "pending"
        self._warmup_error: Optional[str] = None
        self._sis_asr_disabled = False

    @property
    def active_backend(self) -> str:
        return self._active_backend

    def use_huawei_sis(self) -> bool:
        if self._sis_asr_disabled:
            return False
        pref = str(self.cfg.get("asr.provider", "auto")).lower()
        if pref in ("auto", "huawei_sis"):
            return self.cfg.has_huawei_cloud_auth
        return False

    def warmup_async(self) -> None:
        if self.use_huawei_sis():
            self._active_backend = "huawei_sis"
            self.bus.emit("engine_status", asr="华为云 SIS")
            if str(self.cfg.get("asr.provider", "auto")).lower() == "auto":
                # 同步在后台线程预热本地 Whisper 缓存，避免 SIS 未开通时首次说话卡顿
                threading.Thread(
                    target=self._ensure_whisper_loaded,
                    args=(True,),
                    name="shengban-whisper-prewarm",
                    daemon=True,
                ).start()
            return
        threading.Thread(target=self._ensure_whisper_loaded, name="shengban-whisper-warmup", daemon=True).start()

    def _ensure_whisper_loaded(self, silent_prewarm: bool = False):
        with self._whisper_lock:
            if self._whisper_model is not None:
                return self._whisper_model

            from faster_whisper import WhisperModel
            import ctranslate2

            model_size = str(self.cfg.get("asr.whisper_model", "small"))
            pref_dev = str(self.cfg.get("asr.whisper_device", "auto")).lower()

            candidates = []
            if pref_dev in ("auto", "cuda") and ctranslate2.get_cuda_device_count() > 0:
                candidates.append(("cuda", "float16"))
            candidates.append(("cpu", "int8"))

            for dev, ctype in candidates:
                try:
                    logger.info("正在加载本机语音识别模型 faster-whisper (%s, %s/%s)...", model_size, dev, ctype)
                    if not silent_prewarm:
                        self.bus.emit("engine_status", asr=f"加载本地识别 ({dev.upper()})")
                    try:
                        model = WhisperModel(model_size, device=dev, compute_type=ctype, local_files_only=True)
                    except Exception:
                        model = WhisperModel(model_size, device=dev, compute_type=ctype)
                    # 用一段静音做轻量验证，防止 CUDA 缺 cuDNN 运行时报错
                    if dev == "cuda":
                        dummy = np.zeros(8000, dtype=np.float32)
                        segs, _ = model.transcribe(dummy, language="zh", beam_size=1)
                        list(segs)
                    self._whisper_model = model
                    self._whisper_device = dev
                    if not silent_prewarm:
                        self._active_backend = f"faster_whisper_{dev}"
                        label = f"本地 Whisper ({'RTX GPU' if dev == 'cuda' else 'CPU'})"
                        self.bus.emit("engine_status", asr=label)
                    logger.info("语音识别就绪: 本地 Whisper (%s)", "RTX GPU" if dev == "cuda" else "CPU")
                    return model
                except Exception as exc:
                    logger.warning("faster-whisper (%s/%s) 不可用，自动切换下一种方式: %s", dev, ctype, exc)
                    self._warmup_error = str(exc)

            self._active_backend = "unavailable"
            self.bus.emit("engine_status", asr="识别未就绪")
            return None

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        if audio is None or len(audio) < int(sample_rate * 0.2):
            return ""
        peak = float(np.max(np.abs(audio)))
        dur = len(audio) / float(sample_rate)
        if peak < 0.0025:
            logger.info("录音音量过低（时长=%.2fs, 峰值=%.4f），请靠近麦克风或调高系统麦克风增益", dur, peak)
            return ""

        # 去直流偏移并做柔和自动增益归一化，确保电容麦偏轻人声也能稳定听写
        work_audio = audio.astype(np.float32, copy=True)
        work_audio -= float(np.mean(work_audio))
        norm_peak = float(np.max(np.abs(work_audio)))
        if norm_peak > 1e-4:
            target_peak = 0.72
            gain = min(target_peak / norm_peak, 18.0)
            work_audio = np.clip(work_audio * gain, -1.0, 1.0)

        text = ""
        if self.use_huawei_sis():
            try:
                text = self._transcribe_huawei_sis(work_audio, sample_rate)
            except Exception as exc:
                if _is_sis_unsubscribed(exc):
                    self._sis_asr_disabled = True
                    logger.info("华为云 SIS 语音识别尚未在控制台开通（SIS.0004），本次会话自动切回本机识别")
                else:
                    logger.warning("华为云 SIS 识别失败，自动切回本机识别: %s", exc)

        if not text:
            text = self._transcribe_whisper(work_audio, sample_rate)

        logger.info("语音听写结果: %r (时长=%.2fs, 原始峰值=%.4f, 引擎=%s)", text, dur, peak, self._active_backend)
        return text

    def _transcribe_huawei_sis(self, audio: np.ndarray, sample_rate: int) -> str:
        wav_bytes = _encode_wav_bytes(audio, sample_rate)
        b64_data = base64.b64encode(wav_bytes).decode("ascii")
        url = (
            f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com"
            f"/v1/{self.cfg.huawei_project_id}/asr/short-audio"
        )
        payload = {
            "data": b64_data,
            "config": {
                "audio_format": "wav",
                "property": "chinese_16k_general",
                "add_punc": "yes",
                "digit_norm": "yes",
            },
        }
        body = json.dumps(payload).encode("utf-8")
        headers = sign_huawei_request("POST", url, self.cfg.huawei_ak, self.cfg.huawei_sk, body)
        resp = requests.post(url, data=body, headers=headers, timeout=15)
        resp.raise_for_status()
        result = resp.json()
        self._active_backend = "huawei_sis"
        return strip_emoji(result.get("result", {}).get("text", "")).strip()

    def _transcribe_whisper(self, audio: np.ndarray, sample_rate: int) -> str:
        model = self._ensure_whisper_loaded()
        if model is None:
            return ""
        self._active_backend = f"faster_whisper_{getattr(self, '_whisper_device', 'cpu')}"
        prompt = str(self.cfg.get("asr.initial_prompt", ""))
        # 按住说话本身已手动划定起止点，关闭激进 VAD 避免误删轻声人声
        segments, _ = model.transcribe(
            audio,
            language="zh",
            beam_size=2,
            vad_filter=False,
            no_speech_threshold=0.75,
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


class SpeechSynthesizer:
    """语音播报统一接口：华为云 SIS -> Edge-TTS 内存流 -> Windows SAPI5 离线兜底，带双耳立体声方位感。"""

    def __init__(self, cfg: AppConfig, audio_engine: AudioEngine, event_bus: EventBus) -> None:
        self.cfg = cfg
        self.audio = audio_engine
        self.bus = event_bus
        self.rate_pct: int = int(cfg.get("audio.speech_rate_pct", 2))
        self.pan_strength: float = float(cfg.get("audio.stereo_pan_strength", 0.62))
        self._sis_tts_disabled = False
        self._edge_blocked = False
        self._edge_proxy_pref = "unset"
        self._active_backend = "huawei_sis" if self.use_huawei_sis() else "edge_tts"

    def use_huawei_sis(self) -> bool:
        if self._sis_tts_disabled:
            return False
        pref = str(self.cfg.get("tts.provider", "auto")).lower()
        return pref in ("auto", "huawei_sis") and self.cfg.has_huawei_cloud_auth

    def adjust_rate(self, delta: int) -> int:
        self.rate_pct = int(np.clip(self.rate_pct + delta, -30, 50))
        self.bus.emit("speech_rate", rate_pct=self.rate_pct)
        return self.rate_pct

    def x_ratio_to_pan(self, x_ratio: Optional[float]) -> float:
        """将屏幕横向归一化位置 [0.0=最左 .. 0.5=居中 .. 1.0=最右] 映射为柔和双耳声场偏移。"""
        if x_ratio is None:
            return 0.0
        centered = (float(np.clip(x_ratio, 0.0, 1.0)) - 0.5) * 2.0
        return float(centered * self.pan_strength)

    def speak(
        self,
        text: str,
        x_ratio: Optional[float] = None,
        pan: Optional[float] = None,
        interrupt: bool = False,
        block: bool = False,
        is_reply: bool = False,
    ) -> None:
        clean = _clean_for_speech(text)
        if not clean:
            return
        if interrupt:
            self.audio.stop_speech()
        gen = self.audio.speech_generation
        final_pan = pan if pan is not None else self.x_ratio_to_pan(x_ratio)

        self.bus.emit("speech_text", text=clean, pan=round(final_pan, 2))

        try:
            mono = self._synthesize_mono(clean)
            if mono is not None and len(mono) > 0:
                stereo = apply_binaural_pan(mono, pan=final_pan, sr=self.audio.sr)
                self.audio.enqueue_speech_pcm(
                    stereo,
                    text=clean,
                    pan=final_pan,
                    expected_generation=gen,
                    is_reply=is_reply,
                )
                if block:
                    self.audio.wait_until_speech_done()
        except Exception as exc:
            logger.error("语音合成失败: %s", exc)

    def speak_async(
        self,
        text: str,
        x_ratio: Optional[float] = None,
        pan: Optional[float] = None,
        interrupt: bool = False,
        is_reply: bool = False,
    ) -> threading.Thread:
        t = threading.Thread(
            target=self.speak,
            args=(text, x_ratio, pan, interrupt, False, is_reply),
            daemon=True,
        )
        t.start()
        return t

    def _synthesize_mono(self, text: str) -> np.ndarray:
        if self.use_huawei_sis():
            try:
                audio_bytes = self._tts_huawei_sis(text)
                if audio_bytes:
                    self._active_backend = "huawei_sis"
                    return _decode_audio_to_mono_f32(audio_bytes, target_sr=self.audio.sr)
            except Exception as exc:
                if _is_sis_unsubscribed(exc):
                    self._sis_tts_disabled = True
                    logger.info("华为云 SIS 语音合成尚未在控制台开通（SIS.0004），自动切回高自然度神经网络女声")
                else:
                    logger.warning("华为云 SIS 合成失败，自动回退 Edge-TTS: %s", exc)

        pref = str(self.cfg.get("tts.provider", "auto")).lower()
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
        url = (
            f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com"
            f"/v1/{self.cfg.huawei_project_id}/tts"
        )
        speed_val = int(np.clip(self.rate_pct * 5, -500, 500))
        payload = {
            "text": text,
            "config": {
                "audio_format": "mp3",
                "sample_rate": "16000",
                "property": str(self.cfg.get("tts.huawei_property", "chinese_huaxiaomei_common")),
                "speed": speed_val,
                "volume": 60,
            },
        }
        body = json.dumps(payload).encode("utf-8")
        headers = sign_huawei_request("POST", url, self.cfg.huawei_ak, self.cfg.huawei_sk, body)
        resp = requests.post(url, data=body, headers=headers, timeout=12)
        resp.raise_for_status()
        b64_audio = resp.json().get("result", {}).get("data", "")
        return base64.b64decode(b64_audio) if b64_audio else b""

    def _tts_edge(self, text: str) -> bytes:
        voice = str(self.cfg.get("tts.edge_voice", "zh-CN-XiaoxiaoNeural"))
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
            comm = edge_tts.Communicate(text=text, voice=voice, rate=rate_str, proxy=proxy_url)
            buf = io.BytesIO()
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    buf.write(chunk["data"])
            return buf.getvalue()

        async def _run_all() -> bytes:
            last_exc: Optional[Exception] = None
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
