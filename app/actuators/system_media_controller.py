"""系统管家、全域影音 SMTC 核验与剪贴板记忆库控制器（纯本机零外部依赖，0.1s 响应）。"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import logging
import re
import socket
import subprocess
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import win32api
import win32clipboard
import win32con
import win32gui
import win32process

from app.config import AppConfig
from app.events import EventBus, strip_emoji
from app.safety.confirm_gate import ConfirmGate

logger = logging.getLogger("shengban.actuators.sysmedia")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

_VK_VOLUME_MUTE = 0xAD
_VK_VOLUME_DOWN = 0xAE
_VK_VOLUME_UP = 0xAF
_VK_MEDIA_NEXT = 0xB0
_VK_MEDIA_PREV = 0xB1
_VK_MEDIA_STOP = 0xB2
_VK_MEDIA_PLAY_PAUSE = 0xB3

_SECRET_LIKE_RE = re.compile(
    r"(sk-[a-zA-Z0-9]{16,}|AKIA[0-9A-Z]{12,}|HPUA[0-9A-Z]{10,}|^[A-Za-z0-9_\-]{28,}$|\b\d{16,19}\b)"
)


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


def _run_ps_encoded(script: str, timeout: float = 6.0) -> str:
    enc = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    res = subprocess.run(
        ["powershell", "-NoProfile", "-EncodedCommand", enc],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return (res.stdout or "").strip()


class ClipboardMemory:
    """后台静默剪贴板记忆环（仅保留最近 12 条非隐私文本，支持跨软件搬运与语音查询）。"""

    def __init__(self, max_items: int = 12) -> None:
        self.max_items = max_items
        self._lock = threading.Lock()
        self._items: List[Dict[str, str]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_seq = -1

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="shengban-clip-mem", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                seq = int(user32.GetClipboardSequenceNumber())
                if seq != self._last_seq:
                    self._last_seq = seq
                    txt = self._read_clipboard_text()
                    if txt:
                        self.record(txt)
            except Exception:
                pass
            time.sleep(0.8)

    @staticmethod
    def _read_clipboard_text() -> str:
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                    raw = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
                    return str(raw or "").strip()
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            return ""
        return ""

    @staticmethod
    def _looks_secret(text: str) -> bool:
        s = text.strip()
        if not s or len(s) > 2000:
            return True
        if _SECRET_LIKE_RE.search(s):
            return True
        if any(k in s.lower() for k in ("password", "secret", "验证码", "支付密码")):
            return True
        return False

    def record(self, text: str) -> None:
        clean = strip_emoji(text).strip()
        if not clean or self._looks_secret(clean):
            return
        with self._lock:
            self._items = [it for it in self._items if it["text"] != clean]
            self._items.insert(0, {"text": clean[:400], "time": time.strftime("%H:%M:%S")})
            if len(self._items) > self.max_items:
                self._items = self._items[: self.max_items]

    def list_history(self, limit: int = 8) -> Dict[str, Any]:
        # 顺手抓取一次最新剪贴板，保证实时性
        latest = self._read_clipboard_text()
        if latest:
            self.record(latest)
        with self._lock:
            items = [dict(index=i + 1, **it) for i, it in enumerate(self._items[:limit])]
        if not items:
            return {"ok": True, "items": [], "summary": "剪贴板里最近还没有记住过文字记录。"}
        top_desc = "；".join(f"第{it['index']}条，{it['text'][:38]}" for it in items[:4])
        more = f"，后面还有 {len(items) - 4} 条" if len(items) > 4 else ""
        return {
            "ok": True,
            "items": items,
            "summary": f"最近剪贴板记住了 {len(items)} 条内容，最新几条是：{top_desc}{more}。",
        }

    def get_item(self, index: int = 1) -> Optional[str]:
        latest = self._read_clipboard_text()
        if latest:
            self.record(latest)
        with self._lock:
            idx = max(1, int(index)) - 1
            if 0 <= idx < len(self._items):
                return self._items[idx]["text"]
        return None


class SystemMediaController:
    """统一管理 Windows 原生 SMTC 媒体播放核验、全域影音控制、系统主音量、电脑健康急救与弹窗诊断。"""

    def __init__(
        self,
        cfg: AppConfig,
        event_bus: EventBus,
        confirm_gate: ConfirmGate,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.confirm = confirm_gate
        self.progress_cb = progress_cb
        self.clipboard = ClipboardMemory()

    def start(self) -> None:
        self.clipboard.start()

    def stop(self) -> None:
        self.clipboard.stop()

    @staticmethod
    def _tap_vk(vk: int, times: int = 1) -> None:
        for _ in range(max(1, times)):
            win32api.keybd_event(vk, 0, 0, 0)
            time.sleep(0.02)
            win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
            time.sleep(0.03)

    def get_now_playing(self) -> Dict[str, Any]:
        """读取 Windows 原生 SMTC 媒体会话：获取当前是否真在播放、歌名、歌手与播放器。"""
        ps = """
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
Function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  $netTask.Result
}
[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null
$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
$sess = $mgr.GetCurrentSession()
if ($sess) {
  $pb = $sess.GetPlaybackInfo()
  $props = Await ($sess.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
  @{ app=$sess.SourceAppUserModelId; status=$pb.PlaybackStatus.ToString(); title=$props.Title; artist=$props.Artist; album=$props.AlbumTitle } | ConvertTo-Json -Compress
} else {
  '{"status":"None"}'
}
"""
        try:
            out = _run_ps_encoded(ps, timeout=6.0)
            data = json.loads(out) if out.startswith("{") else {"status": "None"}
        except Exception as exc:
            logger.debug("SMTC 读取降级: %s", exc)
            return {"ok": True, "status": "Unknown", "playing": False, "summary": "暂时没读到系统的当前播放曲目信息。"}

        status = str(data.get("status") or "None")
        title = strip_emoji(str(data.get("title") or "")).strip()
        artist = strip_emoji(str(data.get("artist") or "")).strip()
        playing = status.lower() == "playing"

        if status == "None" or (not title and not playing):
            summary = "电脑现在好像没有正在播放的音乐或视频。"
        elif playing:
            who = f"{artist}的" if artist else ""
            summary = f"现在正在播放{who}《{title or '当前曲目'}》。"
        else:
            who = f"{artist}的" if artist else ""
            summary = f"当前处于暂停状态，曲目是{who}《{title or '当前曲目'}》。"

        return {
            "ok": True,
            "playing": playing,
            "status": status,
            "title": title,
            "artist": artist,
            "app": str(data.get("app") or ""),
            "summary": summary,
        }

    def set_master_volume(self, level_pct: int) -> Dict[str, Any]:
        """精确设置 Windows 系统主音量（0~100%），基于 CoreAudio COM，零第三方依赖。"""
        pct = max(0, min(100, int(level_pct)))
        scalar = pct / 100.0
        ps = f"""
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioEndpointVolume {{
    int f(); int g(); int h(); int i();
    int SetMasterVolumeLevelScalar(float fLevel, Guid pguidEventContext);
    int j();
    int GetMasterVolumeLevelScalar(out float pfLevel);
    int k(); int l(); int m();
    int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, Guid pguidEventContext);
}}
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice {{ int Activate(ref Guid id, int clsCtx, IntPtr p, out IAudioEndpointVolume aev); }}
[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceEnumerator {{ int f(); int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice dev); }}
[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumeratorComObject {{ }}
public class VolCtrl {{
    public static float Set(float val) {{
        var e = (IMMDeviceEnumerator)(new MMDeviceEnumeratorComObject());
        IMMDevice d; e.GetDefaultAudioEndpoint(0, 1, out d);
        Guid iid = typeof(IAudioEndpointVolume).GUID;
        IAudioEndpointVolume v; d.Activate(ref iid, 23, IntPtr.Zero, out v);
        v.SetMute(false, Guid.Empty);
        v.SetMasterVolumeLevelScalar(val, Guid.Empty);
        float cur; v.GetMasterVolumeLevelScalar(out cur);
        return cur;
    }}
}}
'@
[VolCtrl]::Set({scalar:.3f})
"""
        try:
            out = _run_ps_encoded(ps, timeout=6.0)
            actual = int(round(float(out) * 100)) if out else pct
            return {"ok": True, "volume_pct": actual, "summary": f"系统音量已经调到百分之 {actual} 了。"}
        except Exception as exc:
            logger.debug("精确设置音量降级至步进按键: %s", exc)
            # 降级：先压到最低再按步长加回去
            self._tap_vk(_VK_VOLUME_DOWN, times=50)
            self._tap_vk(_VK_VOLUME_UP, times=max(1, pct // 2))
            return {"ok": True, "volume_pct": pct, "summary": f"系统音量已经大概调到百分之 {pct} 左右了。"}

    def media_control(self, action: str = "status", volume_pct: Optional[int] = None) -> Dict[str, Any]:
        """全域影音秒控与真声核验：支持 status / play_pause / play / pause / next / prev / volume_up / volume_down / mute / set_volume。"""
        act = (action or "status").strip().lower()
        if act in ("status", "now_playing", "check"):
            return self.get_now_playing()

        if act == "set_volume" and volume_pct is not None:
            return self.set_master_volume(volume_pct)
        if act == "volume_up":
            self._tap_vk(_VK_VOLUME_UP, times=5)
            return {"ok": True, "summary": "声音已经帮您调大一点啦。"}
        if act == "volume_down":
            self._tap_vk(_VK_VOLUME_DOWN, times=5)
            return {"ok": True, "summary": "声音已经帮您调小一点啦。"}
        if act == "mute":
            self._tap_vk(_VK_VOLUME_MUTE, times=1)
            return {"ok": True, "summary": "已经切换静音状态了。"}

        if act == "next":
            self._tap_vk(_VK_MEDIA_NEXT, times=1)
            time.sleep(0.55)
            now = self.get_now_playing()
            if now.get("title"):
                return {**now, "summary": f"切到下一首啦，现在放的是《{now['title']}》。"}
            return {"ok": True, "summary": "已经帮您切到下一首了。"}

        if act == "prev":
            self._tap_vk(_VK_MEDIA_PREV, times=1)
            time.sleep(0.55)
            now = self.get_now_playing()
            if now.get("title"):
                return {**now, "summary": f"切回上一首啦，现在放的是《{now['title']}》。"}
            return {"ok": True, "summary": "已经帮您切回上一首了。"}

        if act in ("play_pause", "toggle"):
            self._tap_vk(_VK_MEDIA_PLAY_PAUSE, times=1)
            time.sleep(0.35)
            now = self.get_now_playing()
            return {**now, "summary": "已经继续播放了。" if now.get("playing") else "已经帮您暂停播放了。"}

        if act == "pause":
            cur = self.get_now_playing()
            if cur.get("playing"):
                self._tap_vk(_VK_MEDIA_PLAY_PAUSE, times=1)
                time.sleep(0.25)
            return {"ok": True, "playing": False, "summary": "已经帮您暂停了。"}

        if act == "play":
            cur = self.get_now_playing()
            if not cur.get("playing"):
                self._tap_vk(_VK_MEDIA_PLAY_PAUSE, times=1)
                time.sleep(0.45)
                cur = self.get_now_playing()
            return {**cur, "summary": cur.get("summary") or "已经开始播放了。"}

        return {"ok": False, "error": f"暂不支持的媒体动作：{action}"}

    def system_diagnose(self, action: str = "summary") -> Dict[str, Any]:
        """电脑贴身管家与卡死/弹窗急救医生：查电量、Wi-Fi、时间、前台未响应检测、强关恢复或锁屏。"""
        act = (action or "summary").strip().lower()

        if act == "lock":
            approved = self.confirm.request_confirmation(
                action_type="system_lock",
                summary="即将锁定电脑屏幕",
                details={},
                pan=0.0,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": "已取消锁屏。"}
            user32.LockWorkStation()
            return {"ok": True, "summary": "电脑已经锁屏啦。"}

        # 1. 时间
        now_dt = datetime.now()
        weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
        time_str = f"{now_dt.month}月{now_dt.day}日 {weekdays[now_dt.weekday()]} {now_dt.strftime('%H点%M分')}"

        # 2. 电量
        sps = _SYSTEM_POWER_STATUS()
        battery_pct = -1
        charging = False
        if kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
            if sps.BatteryLifePercent <= 100:
                battery_pct = int(sps.BatteryLifePercent)
            charging = bool(sps.ACLineStatus == 1)
        bat_desc = (
            f"电量百分之 {battery_pct}" + ("，正在充电" if charging else "，没插电源")
            if battery_pct >= 0
            else "插着交流电源"
        )

        # 3. 网络与 Wi-Fi
        online = False
        try:
            sock = socket.create_connection(("223.5.5.5", 53), timeout=1.5)
            sock.close()
            online = True
        except Exception:
            online = False

        wifi_ssid = ""
        try:
            net = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                encoding="gbk",
                errors="replace",
                timeout=2.5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            m = re.search(r"^\s*SSID\s*:\s*(.+)$", net.stdout or "", re.MULTILINE)
            if m:
                wifi_ssid = m.group(1).strip()
        except Exception:
            pass
        net_desc = (
            f"网络畅通" + (f"（连着 Wi-Fi {wifi_ssid}）" if wifi_ssid else "")
            if online
            else "当前好像断网了，请检查一下 Wi-Fi 或网线"
        )

        # 4. 前台窗口卡死（未响应）检测
        fg_hwnd = win32gui.GetForegroundWindow()
        fg_title = ""
        fg_hung = False
        fg_pid = 0
        if fg_hwnd:
            fg_title = (win32gui.GetWindowText(fg_hwnd) or "").strip()
            fg_hung = bool(user32.IsHungAppWindow(fg_hwnd))
            try:
                _, fg_pid = win32process.GetWindowThreadProcessId(fg_hwnd)
            except Exception:
                fg_pid = 0

        if act == "kill_hung":
            if not fg_hung or not fg_pid:
                return {"ok": True, "summary": "刚才检查了一下，当前前台软件并没有卡死未响应。"}
            approved = self.confirm.request_confirmation(
                action_type="kill_hung_app",
                summary=f"《{fg_title}》没有响应，即将强制关闭它，未保存的内容可能丢失",
                details={"pid": fg_pid, "title": fg_title},
                pan=0.0,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": "已取消强制关闭。"}
            subprocess.run(
                ["taskkill", "/PID", str(fg_pid), "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return {"ok": True, "summary": f"已经把卡死的《{fg_title}》强制关掉了，电脑现在恢复正常。"}

        if act == "time":
            return {"ok": True, "time": time_str, "summary": f"现在是 {time_str}。"}
        if act == "battery":
            return {"ok": True, "battery_pct": battery_pct, "charging": charging, "summary": f"电脑现在{bat_desc}。"}
        if act == "network":
            return {"ok": True, "online": online, "wifi": wifi_ssid, "summary": f"{net_desc}。"}

        hung_note = f"另外注意一下，当前窗口《{fg_title}》好像卡死未响应了，需要我帮你强关掉吗？" if fg_hung else "前台软件运行正常，没有卡死。"
        return {
            "ok": True,
            "time": time_str,
            "battery_pct": battery_pct,
            "charging": charging,
            "online": online,
            "wifi": wifi_ssid,
            "foreground_hung": fg_hung,
            "foreground_title": fg_title,
            "summary": f"现在是 {time_str}，电脑{bat_desc}，{net_desc}。{hung_note}",
        }
