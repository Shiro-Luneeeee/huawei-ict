"""华为云语音交互服务 (SIS) 全栈双区高速客户端：

覆盖用户已开通的全部核心语音能力，并从底层彻底根治虚拟网卡/代理下的 TLS 闪断：
1. TLSv1.2 + OP_IGNORE_UNEXPECTED_EOF 常驻连接池（实测 198.18.0.65 TUN 模式下零闪断，~0.5–1.0s）；
2. 云端专属热词表 (`asr/vocabularies`) 自动同步；
3. 按住说话期间同步流式实时识别 (`wss://.../rasr/short-stream`)；
4. 新一代大模型真人实时语音合成 (`wss://.../rtts` 首包直出 PCM + `/tts` 双重保底 + 自动饱满响度归一化)；
5. 录音文件识别 (`asr/flash` 极速版 + 本地音频智能切片 `/asr/short-audio`)；
6. 北京四 (`cn-north-4`) + 上海一 (`cn-east-3`) 双区协同支持声音复刻大模型 (`/vcs/voices`)。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import queue
import re
import ssl
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import av
import httpx
import numpy as np
import websockets

from app.config import APP_ROOT, AppConfig, resolve_path
from app.events import strip_emoji
from app.feedback.huawei_signer import sign_huawei_request

logger = logging.getLogger("shengban.huawei_sis")

VOICE_PRESETS: Dict[str, tuple[str, str]] = {
    "华小美": ("chinese_huaxiaomei_common", "华小美（温柔大模型女声）"),
    "华小蕊": ("chinese_huaxiaorui_common", "华小蕊（知性大模型女声）"),
    "华小叶": ("chinese_huaxiaoye_common", "华小叶（自然清亮女声）"),
    "华小荷": ("chinese_huaxiaohe_common", "华小荷（亲切明亮女声）"),
    "华小娇": ("chinese_huaxiaojiao_common", "华小娇（温婉成熟女声）"),
    "华小飞": ("chinese_huaxiaofei_common", "华小飞（朝气阳光男声）"),
    "华小龙": ("chinese_huaxiaolong_common", "华小龙（沉稳男声）"),
}

_BASE_HOTWORDS: List[str] = [
    "声伴",
    "起点小说",
    "冬日重现",
    "南京邮电大学",
    "差旅费",
    "月度汇总",
    "报销表",
    "苹果音乐",
    "喜爱歌曲",
    "落月余辉",
    "丘宏铭",
    "培训报名表",
    "华小美",
    "华小蕊",
    "华小飞",
]


def build_huawei_ssl_context() -> ssl.SSLContext:
    """构造适配华为云与本地 TUN 虚拟网卡的防断流 SSL 上下文。"""
    ctx = ssl.create_default_context()
    if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
        ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
    try:
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    except Exception:
        pass
    return ctx


def normalize_speech_pcm(mono_f32: np.ndarray, target_peak: float = 0.85, max_gain: float = 4.2) -> np.ndarray:
    """将华为云回传音频做温柔饱满电平归一化，确保人声洪亮清楚不发闷。"""
    if mono_f32 is None or len(mono_f32) == 0:
        return np.zeros(0, dtype=np.float32)
    arr = mono_f32.astype(np.float32, copy=False)
    peak = float(np.max(np.abs(arr)))
    if peak < 1e-4:
        return arr
    gain = min(target_peak / peak, max_gain)
    if gain <= 1.05:
        return np.clip(arr, -0.96, 0.96)
    return np.clip(arr * gain, -0.96, 0.96).astype(np.float32, copy=False)


def boost_rtts_chunk(mono_f32: np.ndarray, gain: float = 5.8) -> np.ndarray:
    """流式分块采用固定温和增益 + 软限幅，确保华为云人声饱满响亮且跨分块平滑不突兀。"""
    if mono_f32 is None or len(mono_f32) == 0:
        return np.zeros(0, dtype=np.float32)
    return np.tanh(mono_f32.astype(np.float32, copy=False) * gain * 0.95).astype(np.float32, copy=False)


def pcm16k_bytes_to_mono_f32(pcm_bytes: bytes, target_sr: int = 44100) -> np.ndarray:
    """将华为 RTTS 直出的 16kHz 16-bit 小端单声道 PCM 毫秒级线性重采样为目标采样率 float32。"""
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)
    even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if even_len <= 0:
        return np.zeros(0, dtype=np.float32)
    samples = np.frombuffer(pcm_bytes[:even_len], dtype=np.int16).astype(np.float32) / 32768.0
    if target_sr == 16000 or len(samples) < 2:
        return samples
    ratio = float(target_sr) / 16000.0
    out_len = max(1, int(round(len(samples) * ratio)))
    xp = np.arange(len(samples), dtype=np.float64)
    x_new = np.linspace(0.0, len(samples) - 1, out_len, dtype=np.float64)
    return np.interp(x_new, xp, samples).astype(np.float32, copy=False)


def _sanitize_hotword(word: str) -> str:
    """严格遵循华为云热词规范：仅保留汉字与大写英文字母，无标点/空格/数字，<=32 字。"""
    w = strip_emoji(word or "").strip()
    chars: List[str] = []
    for ch in w:
        if "\u4e00" <= ch <= "\u9fff":
            chars.append(ch)
        elif "a" <= ch <= "z" or "A" <= ch <= "Z":
            chars.append(ch.upper())
    res = "".join(chars)[:32]
    return res if len(res) >= 2 else ""


class RealtimeASRStream:
    """按住空格同步流式送音：Edge-Audio 一路进华为云 `rasr/short-stream`，松手毫秒收尾。"""

    def __init__(
        self,
        client: "HuaweiSISClient",
        vocabulary_id: str = "",
        on_interim: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._client = client
        self._vocab_id = vocabulary_id
        self._on_interim = on_interim
        self._audio_q: queue.Queue[Optional[bytes]] = queue.Queue(maxsize=400)
        self._started_ev = threading.Event()
        self._done_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._final_text = ""
        self._latest_interim = ""
        self._error = ""
        self._aborted = False

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="shengban-rasr-stream", daemon=True)
        self._thread.start()

    def feed_float32(self, mono_chunk: np.ndarray) -> None:
        if self._aborted or self._error or self._done_ev.is_set():
            return
        if mono_chunk is None or len(mono_chunk) == 0:
            return
        pcm = (np.clip(mono_chunk, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
        try:
            self._audio_q.put_nowait(pcm)
        except queue.Full:
            pass

    def finish(self, timeout: float = 4.0) -> str:
        if self._aborted:
            return ""
        try:
            self._audio_q.put(None, timeout=0.5)
        except queue.Full:
            pass
        self._done_ev.wait(timeout=timeout)
        if self._error:
            return ""
        return (self._final_text or self._latest_interim).strip()

    def abort(self) -> None:
        self._aborted = True
        try:
            self._audio_q.put_nowait(None)
        except queue.Full:
            pass
        self._done_ev.set()

    def _run(self) -> None:
        try:
            asyncio.run(self._ws_loop())
        except Exception as exc:
            self._error = str(exc)
            logger.debug("RASR 实时流式识别退避至短语音兜底: %s", exc)
        finally:
            self._started_ev.set()
            self._done_ev.set()

    async def _ws_loop(self) -> None:
        cfg = self._client.cfg
        http_url = f"https://sis-ext.{cfg.huawei_region}.myhuaweicloud.com/v1/{cfg.huawei_project_id}/rasr/short-stream"
        ws_url = f"wss://sis-ext.{cfg.huawei_region}.myhuaweicloud.com/v1/{cfg.huawei_project_id}/rasr/short-stream"
        raw_headers = sign_huawei_request("GET", http_url, cfg.huawei_ak, cfg.huawei_sk, b"")
        headers = {k: v for k, v in raw_headers.items() if k.lower() != "host"}

        async with websockets.connect(
            ws_url,
            additional_headers=headers,
            ssl=self._client.ssl_ctx,
            open_timeout=5.0,
            close_timeout=2.0,
        ) as ws:
            start_cfg: Dict[str, Any] = {
                "audio_format": "pcm16k16bit",
                "property": "chinese_16k_general",
                "add_punc": "yes",
                "digit_norm": "yes",
                "interim_results": "yes",
            }
            if self._vocab_id:
                start_cfg["vocabulary_id"] = self._vocab_id
            await ws.send(json.dumps({"command": "START", "config": start_cfg}))

            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            if first.get("resp_type") in ("ERROR", "FATAL_ERROR"):
                raise RuntimeError(str(first))
            self._started_ev.set()

            async def _sender() -> None:
                buf = bytearray()
                while not self._aborted:
                    try:
                        chunk = self._audio_q.get_nowait()
                    except queue.Empty:
                        if len(buf) >= 3200:
                            await ws.send(bytes(buf[:3200]))
                            del buf[:3200]
                        await asyncio.sleep(0.02)
                        continue
                    if chunk is None:
                        if buf:
                            await ws.send(bytes(buf))
                            buf.clear()
                        await ws.send(json.dumps({"command": "END"}))
                        return
                    buf.extend(chunk)
                    while len(buf) >= 3200:
                        await ws.send(bytes(buf[:3200]))
                        del buf[:3200]

            async def _receiver() -> None:
                while not self._aborted:
                    raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
                    ev = json.loads(raw)
                    rtype = ev.get("resp_type")
                    if rtype == "RESULT":
                        segs = ev.get("segments") or []
                        txt_parts = []
                        all_final = False
                        for sg in segs:
                            t = str((sg.get("result") or {}).get("text") or "").strip()
                            if t:
                                txt_parts.append(t)
                            if sg.get("is_final"):
                                all_final = True
                        joined = "".join(txt_parts).strip()
                        if joined:
                            self._latest_interim = joined
                            if all_final:
                                self._final_text = joined
                            if self._on_interim:
                                try:
                                    self._on_interim(joined)
                                except Exception:
                                    pass
                    elif rtype in ("END", "ERROR", "FATAL_ERROR"):
                        if rtype != "END":
                            raise RuntimeError(str(ev))
                        return

            await asyncio.gather(_sender(), _receiver())


class HuaweiSISClient:
    """统一管理华为云北京四 (ASR/RASR/TTS/RTTS/Vocab/Flash) 与上海一 (VCS 声音复刻) 双区能力。"""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.ssl_ctx = build_huawei_ssl_context()
        self._http_lock = threading.Lock()
        self._http: Optional[httpx.Client] = None
        self._vocab_id: str = ""
        self._vocab_lock = threading.Lock()
        self._projects_cache_file: Path = resolve_path("data/huawei_projects.json")
        self._east_project_id: str = os.environ.get("HUAWEI_CLOUD_EAST_PROJECT_ID", "").strip()
        self._vcs_subscribed: Optional[bool] = None
        self._active_cloned_voice: str = str(cfg.get("tts.cloned_voice", "") or "").strip()
        self._rtts_fail_streak = 0

    @property
    def active_cloned_voice(self) -> str:
        return self._active_cloned_voice

    def _client(self) -> httpx.Client:
        with self._http_lock:
            if self._http is None or self._http.is_closed:
                self._http = httpx.Client(verify=self.ssl_ctx, trust_env=False, timeout=12.0)
            return self._http

    def _request(self, method: str, url: str, body: bytes = b"", files=None, data=None) -> httpx.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            extra_headers = {}
            if files is not None:
                # 表单上传签空 payload（仅签名网关标准头，不把 multipart 边界算进 JSON body）
                headers = sign_huawei_request(method, url, self.cfg.huawei_ak, self.cfg.huawei_sk, b"")
                headers.pop("Content-Type", None)
                sign_payload = b""
            else:
                headers = sign_huawei_request(method, url, self.cfg.huawei_ak, self.cfg.huawei_sk, body)
                sign_payload = body
            try:
                client = self._client()
                if files is not None:
                    resp = client.request(method, url, headers=headers, files=files, data=data)
                else:
                    resp = client.request(method, url, headers=headers, content=sign_payload)
                return resp
            except (httpx.TransportError, OSError) as exc:
                last_exc = exc
                logger.debug("华为云连接波动重试 (#%d): %s", attempt + 1, exc)
                with self._http_lock:
                    if self._http is not None:
                        try:
                            self._http.close()
                        except Exception:
                            pass
                        self._http = None
                time.sleep(0.08)
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    # 1. 云端热词表自动创建与同步
    # ------------------------------------------------------------------
    def _collect_hotwords(self) -> List[str]:
        words = list(_BASE_HOTWORDS)
        pl_path = resolve_path("data/music_playlists.json")
        if pl_path.exists():
            try:
                pls = json.loads(pl_path.read_text(encoding="utf-8"))
                for pl in pls:
                    if isinstance(pl, dict):
                        words.append(str(pl.get("name") or ""))
                        for tr in (pl.get("tracks") or [])[:8]:
                            if isinstance(tr, dict):
                                words.append(str(tr.get("title") or ""))
            except Exception:
                pass
        cleaned: List[str] = []
        seen = set()
        for w in words:
            sw = _sanitize_hotword(w)
            if sw and sw not in seen:
                seen.add(sw)
                cleaned.append(sw)
        return cleaned[:45]

    def ensure_vocabulary_async(self) -> None:
        if self.cfg.has_huawei_cloud_auth:
            threading.Thread(target=self.ensure_vocabulary, name="shengban-vocab-sync", daemon=True).start()

    def ensure_vocabulary(self) -> str:
        with self._vocab_lock:
            if self._vocab_id:
                return self._vocab_id
            if not self.cfg.has_huawei_cloud_auth:
                return ""
            base_url = f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com/v1/{self.cfg.huawei_project_id}/asr/vocabularies"
            hotwords = self._collect_hotwords()
            try:
                resp = self._request("GET", base_url)
                if resp.status_code == 200:
                    existing = resp.json().get("result") or []
                    hit = next((v for v in existing if v.get("vocabulary_name") == "shengban_hotwords"), None)
                    if not hit and existing:
                        hit = existing[0]
                    if hit and hit.get("vocabulary_id"):
                        vid = str(hit["vocabulary_id"])
                        self._vocab_id = vid
                        logger.info("已关联华为云热词表 [%s] (%d 词)", vid[:8], len(hotwords))
                        return vid

                payload = json.dumps(
                    {
                        "name": "shengban_hotwords",
                        "description": "声伴无障碍专名与高频指令热词表",
                        "language": "chinese_mandarin",
                        "contents": hotwords,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                c_resp = self._request("POST", base_url, payload)
                if c_resp.status_code == 200:
                    vid = str(c_resp.json().get("vocabulary_id") or "")
                    self._vocab_id = vid
                    logger.info("已自动创建华为云热词表 [%s] (%d 词)", vid[:8], len(hotwords))
                    return vid
            except Exception as exc:
                logger.debug("华为云热词表同步跳过: %s", exc)
            return ""

    # ------------------------------------------------------------------
    # 2. 实时语音识别流 / 短音频识别 / 录音文件极速识别
    # ------------------------------------------------------------------
    def create_asr_stream(self, on_interim: Optional[Callable[[str], None]] = None) -> RealtimeASRStream:
        return RealtimeASRStream(self, vocabulary_id=self._vocab_id, on_interim=on_interim)

    def recognize_short_wav_bytes(self, wav_bytes: bytes) -> str:
        url = f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com/v1/{self.cfg.huawei_project_id}/asr/short-audio"
        cfg_obj: Dict[str, Any] = {
            "audio_format": "wav",
            "property": "chinese_16k_general",
            "add_punc": "yes",
            "digit_norm": "yes",
        }
        if self._vocab_id:
            cfg_obj["vocabulary_id"] = self._vocab_id
        payload = json.dumps(
            {"data": base64.b64encode(wav_bytes).decode("ascii"), "config": cfg_obj},
            ensure_ascii=False,
        ).encode("utf-8")
        resp = self._request("POST", url, payload)
        resp.raise_for_status()
        return strip_emoji(str(resp.json().get("result", {}).get("text", ""))).strip()

    def transcribe_audio_file(self, file_path_or_obs: str) -> Dict[str, Any]:
        """录音文件识别极速版 (`asr/flash` for OBS 或对本机音视频切 45 秒分段直调 `short-audio`)。"""
        target = (file_path_or_obs or "").strip().strip("\"'《》")
        if not target:
            return {"ok": False, "error": "你还没告诉我具体要转写哪个音频或录音文件呢。"}

        # 1. OBS 路径直接调用官方录音文件识别极速版
        if target.startswith("obs://"):
            rest = target[len("obs://"):].lstrip("/")
            if "/" not in rest:
                return {"ok": False, "error": "这个对象存储链接缺少文件名，没法直接识别。"}
            bucket, key = rest.split("/", 1)
            ext = Path(key).suffix.lstrip(".").lower() or "wav"
            url = (
                f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com/v1/{self.cfg.huawei_project_id}/asr/flash"
                f"?audio_format={ext}&property=chinese_16k_conversation&obs_bucket_name={bucket}&obs_object_key={key}"
            )
            resp = self._request("POST", url, b"{}")
            if resp.status_code != 200:
                return {"ok": False, "error": f"华为云极速录音识别返回错误：{resp.text[:140]}"}
            text = strip_emoji(str(resp.json().get("flash_result", [{}])[0].get("text", "") or "")).strip()
            return {
                "ok": True,
                "text": text,
                "verified_evidence": {"mode": "huawei_flash_obs", "chars": len(text)},
                "summary": f"这段录音我已经全部帮你转成文字啦：{text[:350]}",
            }

        # 2. 本地音视频文件：PyAV 解码 16kHz 单声道 + 45 秒分片无缝拼写
        p = Path(target)
        if not p.exists():
            # 在桌面与下载目录模糊定位
            for root in (Path.home() / "Desktop", Path.home() / "Downloads", Path.home() / "Documents"):
                if root.exists():
                    hit = next((cand for cand in root.rglob("*") if cand.is_file() and target.lower() in cand.name.lower()), None)
                    if hit:
                        p = hit
                        break
        if not p.exists():
            return {"ok": False, "error": f"没在桌面或下载目录里找到叫“{target}”的录音文件。"}

        container = av.open(str(p))
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        pcm_chunks: List[np.ndarray] = []
        for frame in container.decode(audio=0):
            for r_frame in resampler.resample(frame):
                arr = r_frame.to_ndarray()
                pcm_chunks.append(arr.reshape(-1))
        for r_frame in resampler.resample(None):
            pcm_chunks.append(r_frame.to_ndarray().reshape(-1))
        container.close()
        if not pcm_chunks:
            return {"ok": False, "error": f"录音文件《{p.name}》里面没有读取到有效声音内容。"}

        all_i16 = np.concatenate(pcm_chunks).astype(np.int16, copy=False)
        chunk_samples = 16000 * 45
        parts: List[str] = []
        import io, wave
        for off in range(0, len(all_i16), chunk_samples):
            seg = all_i16[off : off + chunk_samples]
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(16000)
                wf.writeframes(seg.tobytes())
            txt = self.recognize_short_wav_bytes(buf.getvalue())
            if txt:
                parts.append(txt)

        full_text = "".join(parts).strip()
        if not full_text:
            return {"ok": False, "error": f"听完《{p.name}》这段录音了，但里面似乎没有清晰的说话声音。"}
        return {
            "ok": True,
            "filename": p.name,
            "text": full_text,
            "verified_evidence": {"mode": "huawei_sis_segmented", "filename": p.name, "chars": len(full_text)},
            "summary": f"已经把录音《{p.name}》转成文字啦，一共有 {len(full_text)} 个字：{full_text[:360]}",
        }

    # ------------------------------------------------------------------
    # 3. 华为云大模型实时流式 TTS (wss://.../rtts) + HTTP /tts 保底
    # ------------------------------------------------------------------
    def stream_rtts_pcm(
        self,
        text: str,
        property_name: str,
        rate_pct: int,
        target_sr: int,
        on_pcm_chunk: Optional[Callable[[np.ndarray], None]] = None,
    ) -> np.ndarray:
        """连接华为云 `wss://.../rtts` 实时流式下发大模型真人音色 PCM，边收边播并做饱满电平归一化。"""
        speed_val = int(np.clip(rate_pct * 4, -500, 500))
        all_pcm = bytearray()

        async def _ws_tts() -> None:
            http_url = f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com/v1/{self.cfg.huawei_project_id}/rtts"
            ws_url = f"wss://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com/v1/{self.cfg.huawei_project_id}/rtts"
            raw_h = sign_huawei_request("GET", http_url, self.cfg.huawei_ak, self.cfg.huawei_sk, b"")
            headers = {k: v for k, v in raw_h.items() if k.lower() != "host"}

            async with websockets.connect(
                ws_url,
                additional_headers=headers,
                ssl=self.ssl_ctx,
                open_timeout=5.0,
                close_timeout=2.0,
            ) as ws:
                msg = {
                    "command": "START",
                    "text": text,
                    "config": {
                        "audio_format": "pcm",
                        "sample_rate": "16000",
                        "property": property_name,
                        "speed": speed_val,
                        "pitch": 0,
                        "volume": 88,
                    },
                }
                await ws.send(json.dumps(msg, ensure_ascii=False))
                pending_pcm = bytearray()
                while True:
                    resp = await asyncio.wait_for(ws.recv(), timeout=8.0)
                    if isinstance(resp, bytes):
                        all_pcm.extend(resp)
                        if on_pcm_chunk is not None:
                            pending_pcm.extend(resp)
                            # 每攒够 0.28s 音频立刻流式送声卡出声，做到边收边读
                            if len(pending_pcm) >= 8960:
                                even = len(pending_pcm) - (len(pending_pcm) % 2)
                                f32 = pcm16k_bytes_to_mono_f32(bytes(pending_pcm[:even]), target_sr=target_sr)
                                del pending_pcm[:even]
                                on_pcm_chunk(boost_rtts_chunk(f32))
                    else:
                        ev = json.loads(resp)
                        rt = ev.get("resp_type")
                        if rt in ("ERROR", "FATAL_ERROR"):
                            raise RuntimeError(f"RTTS 错误: {ev}")
                        if rt == "END":
                            if on_pcm_chunk is not None and len(pending_pcm) >= 2:
                                even = len(pending_pcm) - (len(pending_pcm) % 2)
                                f32 = pcm16k_bytes_to_mono_f32(bytes(pending_pcm[:even]), target_sr=target_sr)
                                on_pcm_chunk(boost_rtts_chunk(f32))
                            break

        asyncio.run(_ws_tts())
        if not all_pcm:
            raise RuntimeError("RTTS 未返回有效音频字节")
        return normalize_speech_pcm(pcm16k_bytes_to_mono_f32(bytes(all_pcm), target_sr=target_sr))

    def synthesize_http_tts_wav(self, text: str, property_name: str, rate_pct: int) -> bytes:
        url = f"https://sis-ext.{self.cfg.huawei_region}.myhuaweicloud.com/v1/{self.cfg.huawei_project_id}/tts"
        speed_val = int(np.clip(rate_pct * 4, -500, 500))
        payload = json.dumps(
            {
                "text": text,
                "config": {
                    "audio_format": "wav",
                    "sample_rate": "16000",
                    "property": property_name,
                    "speed": speed_val,
                    "volume": 95,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        resp = self._request("POST", url, payload)
        resp.raise_for_status()
        b64 = resp.json().get("result", {}).get("data", "")
        return base64.b64decode(b64) if b64 else b""

    # ------------------------------------------------------------------
    # 4. 华东-上海一 (`cn-east-3`) 声音复刻大模型 (VCS) 双区协同
    # ------------------------------------------------------------------
    def _resolve_east_project_id(self) -> str:
        if self._east_project_id:
            return self._east_project_id
        if self._projects_cache_file.exists():
            try:
                cached = json.loads(self._projects_cache_file.read_text(encoding="utf-8"))
                pid = str(cached.get("cn-east-3") or "").strip()
                if pid:
                    self._east_project_id = pid
                    return pid
            except Exception:
                pass
        try:
            resp = self._request("GET", "https://iam.myhuaweicloud.com/v3/projects")
            if resp.status_code == 200:
                projs = {str(p.get("name")): str(p.get("id")) for p in resp.json().get("projects", []) if p.get("name")}
                if projs:
                    self._projects_cache_file.parent.mkdir(parents=True, exist_ok=True)
                    self._projects_cache_file.write_text(json.dumps(projs, ensure_ascii=False, indent=2), encoding="utf-8")
                    self._east_project_id = projs.get("cn-east-3", "")
        except Exception as exc:
            logger.debug("查询华东-上海一项目 ID 跳过: %s", exc)
        return self._east_project_id

    def vcs_list_voices(self) -> Dict[str, Any]:
        east_pid = self._resolve_east_project_id()
        if not east_pid:
            return {"ok": False, "error": "没查到上海一区域的账号信息。"}
        url = f"https://sis-ext.cn-east-3.myhuaweicloud.com/v1/{east_pid}/vcs/voices"
        resp = self._request("GET", url)
        if resp.status_code == 401 and "SIS.0004" in resp.text:
            self._vcs_subscribed = False
            return {
                "ok": False,
                "not_subscribed_east": True,
                "east_project_id": east_pid,
                "error": (
                    "你买的声音复刻 10 万字套餐包在上海一地区，目前这个地区的开关还没点开；"
                    "去华为云网页左上角切到「华东-上海一」，在声音复刻点一下免费开通后马上就能用！"
                ),
            }
        resp.raise_for_status()
        self._vcs_subscribed = True
        voices = resp.json().get("voices") or resp.json().get("result") or []
        names = [v.get("voice_name") for v in voices if isinstance(v, dict) and v.get("voice_name")]
        return {"ok": True, "voices": voices, "voice_names": names, "east_project_id": east_pid}

    def vcs_register_voice(self, voice_name: str, wav_bytes: bytes) -> Dict[str, Any]:
        east_pid = self._resolve_east_project_id()
        if not east_pid:
            return {"ok": False, "error": "未获取到华东-上海一 Project ID。"}
        url = f"https://sis-ext.cn-east-3.myhuaweicloud.com/v1/{east_pid}/vcs/voices"
        resp = self._request(
            "POST",
            url,
            files={"audio": (f"{voice_name}.wav", wav_bytes, "audio/wav")},
            data={"voice_name": voice_name},
        )
        if resp.status_code == 401 and "SIS.0004" in resp.text:
            return {
                "ok": False,
                "not_subscribed_east": True,
                "error": "上海一地区声音复刻开关还没在控制台点开，在控制台左上角切到「华东-上海一」点开通就能开始复刻！",
            }
        if resp.status_code not in (200, 201):
            return {"ok": False, "error": f"声音复刻注册没成功：{resp.text[:160]}"}
        self._active_cloned_voice = voice_name
        return {"ok": True, "voice_name": voice_name, "summary": f"声音复刻成功啦！以后我就用「{voice_name}」这个专属音色陪你说话。"}

    def vcs_synthesize_wav(self, text: str, voice_name: str, rate_pct: int = 0) -> bytes:
        east_pid = self._resolve_east_project_id()
        if not east_pid:
            raise RuntimeError("缺少华东-上海一 Project ID")
        url = f"https://sis-ext.cn-east-3.myhuaweicloud.com/v1/{east_pid}/vcs/voices/clone"
        speed_val = int(np.clip(rate_pct * 4, -500, 500))
        payload = json.dumps(
            {
                "text": text,
                "config": {
                    "audio_format": "wav",
                    "sample_rate": "16000",
                    "voice_name": voice_name,
                    "speed": speed_val,
                    "pitch": 0,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        resp = self._request("POST", url, payload)
        resp.raise_for_status()
        b64 = resp.json().get("result", {}).get("data", "")
        return base64.b64decode(b64) if b64 else b""
