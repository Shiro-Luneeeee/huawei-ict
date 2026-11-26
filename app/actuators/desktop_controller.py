"""场景三执行器：桌面软件置顶免打扰、安全放大(175%-200%)与复原、UIA+OCR双层控窗、弹窗抑制与微信附件查找。"""
from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import winreg
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from pypinyin import Style as _PinyinStyle, lazy_pinyin as _lazy_pinyin
except Exception:
    _lazy_pinyin = None
    _PinyinStyle = None

import pyautogui
pyautogui.FAILSAFE = False  # 视障用户常不用鼠标，指针极易停在屏幕四角，关闭角落急停防误报崩溃（改由 Esc 毫秒急停保障安全）
import win32api
import win32clipboard
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageGrab

from app.actuators.ocr_engine import OCREngine
from app.actuators.office_controller import OfficeController
from app.config import AppConfig, resolve_path
from app.events import EventBus, strip_emoji
from app.safety.confirm_gate import ConfirmGate
from app.safety.snapshot_mgr import SnapshotManager

logger = logging.getLogger("shengban.actuators.desktop")

user32 = ctypes.windll.user32
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
_ENUM_WINDOWS_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [_ENUM_WINDOWS_PROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

# 中文软件别名映射到常见窗口标题/进程/快捷方式/Store App 关键词
_APP_ALIASES: Dict[str, List[str]] = {
    "微信": ["微信", "wechat", "weixin"],
    "qq": ["qq", "tencent qq"],
    "苹果音乐": ["apple music", "苹果音乐", "applemusic"],
    "音乐": ["apple music", "网易云音乐", "qq音乐", "cloudmusic", "spotify", "音乐"],
    "网易云音乐": ["网易云音乐", "cloudmusic"],
    "steam": ["steam", "蒸汽平台"],
    "记事本": ["记事本", "notepad"],
    "计算器": ["计算器", "calculator", "calc"],
    "设置": ["设置", "settings"],
    "照片": ["照片", "photos"],
    "浏览器": ["chrome", "google chrome"],
    "谷歌浏览器": ["chrome", "google chrome"],
    "edge": ["edge", "microsoft edge"],
    "表格": ["excel", "wps表格"],
    "文档": ["word", "wps文字"],
    "资源管理器": ["文件资源管理器", "explorer"],
}

_CHAT_APP_HINTS = ("微信", "wechat", "weixin", "qq", "钉钉", "飞书", "telegram")
_MEDIA_APP_HINTS = ("apple music", "苹果音乐", "网易云音乐", "qq音乐", "spotify", "酷狗", "酷我", "music")


def _to_pinyin_tokens(text: str) -> Tuple[List[str], str]:
    """将中文词句转为无声调拼音序列与南方模糊音归一化串，实现语音同音联系人精准检索。"""
    clean = re.sub(r"[\s·•\-_'\"‘’“”《》【】\[\]()（）:：,，.。!?！？]+", "", (text or "").lower())
    if not clean:
        return [], ""
    if _lazy_pinyin is not None:
        toks = [t.lower() for t in _lazy_pinyin(clean, errors="default") if t.strip()]
    else:
        toks = list(clean)
    joined = "".join(toks)
    # 常见前后鼻音、平翘舌、n/l/r/h/f 模糊音归一
    fuzzy = re.sub(r"^(zh|ch|sh)|(?<=[aeiou])ng|(?<=^[nlrfh])", lambda m: {
        "zh": "z", "ch": "c", "sh": "s", "ng": "n"
    }.get(m.group(0), m.group(0)), joined)
    fuzzy_toks: List[str] = []
    for tk in toks:
        ft = tk
        for src, dst in (("zh", "z"), ("ch", "c"), ("sh", "s"), ("ing", "in"), ("eng", "en"), ("ang", "an")):
            ft = ft.replace(src, dst)
        if ft.startswith("l"):
            ft = "n" + ft[1:]
        elif ft.startswith("f"):
            ft = "h" + ft[1:]
        fuzzy_toks.append(ft)
    return fuzzy_toks, "".join(fuzzy_toks) or fuzzy


def _phonetic_name_score(query: str, candidate: str) -> float:
    """结合字面匹配与拼音同音近音相似度评分（如 洛月余晖/路由于归 -> 落月余辉）。"""
    base = _fuzzy_score(query, candidate)
    if base >= 0.88:
        return base
    q_toks, q_py = _to_pinyin_tokens(query)
    c_toks, c_py = _to_pinyin_tokens(candidate)
    if not q_py or not c_py or len(q_py) < 2 or len(c_py) < 2:
        return base
    if q_py == c_py and abs(len(q_toks) - len(c_toks)) <= 1:
        return max(base, 0.93)
    if q_py in c_py and len(q_toks) >= 2:
        return max(base, 0.85)
    seq_ratio = difflib.SequenceMatcher(None, q_py, c_py).ratio()
    # 3 字以上连续近音姓名（如 Whisper 听岔的 “路由于归” nu-you-yu-gui -> “落月余辉” nuo-yue-yu-hui）
    if len(q_toks) >= 3 and len(q_toks) == len(c_toks):
        syl_scores = [difflib.SequenceMatcher(None, qt, ct).ratio() for qt, ct in zip(q_toks, c_toks)]
        syl_avg = sum(syl_scores) / len(q_toks)
        init_hits = sum(1 for qt, ct in zip(q_toks, c_toks) if qt[:1] == ct[:1] or (len(qt) >= 2 and len(ct) >= 2 and qt[-2:] == ct[-2:]))
        if syl_avg >= 0.66 and init_hits >= len(q_toks):
            return max(base, 0.78 + 0.16 * syl_avg)
    if seq_ratio >= 0.80 and abs(len(q_toks) - len(c_toks)) <= 1:
        return max(base, 0.72 + 0.22 * seq_ratio)
    return base


def _norm_match(text: str) -> str:
    """去除标点、空格并转小写，用于鲁棒模糊匹配中英文混合控件名（如 systemo的电台 / systemo's Station）。"""
    return re.sub(r"[\s·•\-_'\"‘’“”《》【】\[\]()（）:：,，.。!?！？]+", "", (text or "").lower())


def _fuzzy_score(query: str, candidate: str) -> float:
    nq = _norm_match(query)
    nc = _norm_match(candidate)
    if not nq or not nc:
        return 0.0
    if nq == nc:
        return 1.0

    # 数字强校验：防止 Track 17 / 第3章 误命中 Track 1 / 第1章
    q_nums = re.findall(r"\d+", query.lower())
    c_nums = re.findall(r"\d+", candidate.lower())
    if q_nums and c_nums:
        if any(qn not in c_nums for qn in q_nums):
            return 0.0

    if nq in nc:
        return 0.88 + 0.10 * (len(nq) / max(len(nc), 1))
    if nc in nq and len(nc) >= 2:
        return 0.78 + 0.10 * (len(nc) / max(len(nq), 1))

    # 兼容中文口语助词“的”有无差异（如“systemo的电台”与“Systemo电台”）
    nq_no_de = nq.replace("的", "")
    nc_no_de = nc.replace("的", "")
    if nq_no_de and nc_no_de:
        if nq_no_de == nc_no_de:
            return 0.94
        if nq_no_de in nc_no_de:
            return 0.84
        if nc_no_de in nq_no_de and len(nc_no_de) >= 2:
            return 0.76

    # 多词词元匹配（严禁单字母打散匹配，防止 "System Small" 误匹配 "Binary ... Mili"）
    raw_tokens = [t for t in re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", query.lower()) if t]
    generic_stops = {"track", "single", "favorited", "minutes", "seconds", "按钮", "图标", "打开", "点击"}
    core_tokens = [t for t in raw_tokens if t not in generic_stops]
    tokens = core_tokens if core_tokens else raw_tokens
    if tokens:
        cand_lower = candidate.lower()
        hit = 0
        for tok in tokens:
            if tok.isascii() and tok.isalpha():
                if re.search(rf"(?<![a-z]){re.escape(tok)}(?![a-z])", cand_lower):
                    hit += 1
            elif tok in nc or tok.replace("的", "") in nc_no_de:
                hit += 1
        ratio = hit / len(tokens)
        if ratio >= 0.80:
            return 0.68 + 0.16 * ratio
    return 0.0

# 常用本机软件的标准可执行文件名与注册表线索
_APP_KNOWN_EXES: Dict[str, List[str]] = {
    "微信": [
        r"C:\Program Files\Tencent\Weixin\Weixin.exe",
        r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
        r"C:\Program Files\Tencent\WeChat\WeChat.exe",
        r"C:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
        r"D:\Program Files\Tencent\Weixin\Weixin.exe",
        r"D:\Program Files\Tencent\WeChat\WeChat.exe",
        r"D:\Program Files (x86)\Tencent\WeChat\WeChat.exe",
        r"E:\Program Files\Tencent\Weixin\Weixin.exe",
        r"E:\Program Files\Tencent\WeChat\WeChat.exe",
    ],
    "记事本": ["notepad.exe"],
    "计算器": ["calc.exe"],
    "资源管理器": ["explorer.exe"],
    "谷歌浏览器": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ],
    "浏览器": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "steam": [
        r"C:\Program Files (x86)\Steam\steam.exe",
        r"C:\Program Files\Steam\steam.exe",
        r"D:\Steam\steam.exe",
        r"E:\Steam\steam.exe",
    ],
}

_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x01000

# 常见右下角推广/新闻弹窗特征词（后台压制防抢焦点）
_PROMO_POPUP_HINTS = (
    "wps热点",
    "今日热点",
    "新闻推荐",
    "每日推荐",
    "迷你首页",
    "推广",
    "活动弹窗",
    "广告",
    "热点资讯",
)


# 常见窗口外壳/浏览器栏位噪音控件词（识别桌面内容时自动过滤，绝不念给盲人听）
_UI_CHROME_EXACT = {
    "最小化", "最大化", "还原", "关闭", "系统", "系统菜单", "关闭标签页", "新标签页",
    "添加标签页", "搜索标签页", "地址和搜索栏", "重新加载", "刷新", "前进", "后退",
    "主菜单", "自定义及控制", "更多工具", "收藏此页", "个人资料", "扩展程序",
    "Minimize", "Maximize", "Restore", "Close", "System", "Close Tab", "New Tab",
    "Reload", "Back", "Forward", "Address and search bar", "Chrome", "Edge",
    "竖直滚动条", "水平滚动条", "向下滚动", "向上滚动", "向右滚动", "向左滚动",
}
_URL_PATTERN = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_BROWSER_TITLE_SUFFIX = re.compile(r"\s*[-—|]\s*(Google Chrome|Microsoft\u200b?\s*Edge|Firefox|Mozilla Firefox)\s*$", re.IGNORECASE)


def _clean_window_title(raw: str) -> str:
    cleaned = _BROWSER_TITLE_SUFFIX.sub("", strip_emoji(raw or "")).strip()
    return cleaned or "当前窗口"


def _is_chrome_noise(name: str) -> bool:
    s = (name or "").strip()
    if not s or len(s) <= 1:
        return True
    if s in _UI_CHROME_EXACT:
        return True
    if _URL_PATTERN.search(s):
        return True
    lower = s.lower()
    if any(tok in lower for tok in ("关闭标签页", "new tab", "address and search", "chrome://", "edge://", "file:///")):
        return True
    return False


@dataclass
class DesktopElement:
    index: int
    name: str
    control_type: str
    source: str          # "uia" | "ocr"
    center_x: int
    center_y: int
    x_ratio: float       # 0.0 (左) .. 1.0 (右)
    sensitive: bool = False


class DesktopController:
    def __init__(
        self,
        cfg: AppConfig,
        event_bus: EventBus,
        ocr_engine: OCREngine,
        confirm_gate: ConfirmGate,
        snapshots: SnapshotManager,
        office_ctrl: OfficeController,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.ocr = ocr_engine
        self.confirm = confirm_gate
        self.snapshots = snapshots
        self.office = office_ctrl
        self.progress_cb = progress_cb

        self._last_hwnd: Optional[int] = None
        self._last_app_title: str = ""
        self._last_elements: List[DesktopElement] = []
        self._remaining_blocks: List[str] = []
        self._last_read_ts: float = 0.0
        self.sysmedia: Any = None
        self._scaled_windows: Dict[int, Dict[str, Any]] = {}  # hwnd -> original rect & zoom steps
        self._start_apps_cache: Optional[List[Dict[str, str]]] = None
        self._popup_stop = threading.Event()
        self._popup_thread: Optional[threading.Thread] = None
        self._cancel_event: Optional[threading.Event] = None

        self.snapshots.register_window_undo_hook(self._undo_window_scale)
        atexit.register(self.restore_all_scaled_windows)

    def set_cancel_event(self, cancel_ev: Optional[threading.Event]) -> None:
        """注入主程序任务急停信号：用户一打断或按 Esc，所有滚屏/翻页/OCR 循环 0.1s 内立刻撒手停住。"""
        self._cancel_event = cancel_ev

    def _is_cancelled(self) -> bool:
        return bool(self._cancel_event is not None and self._cancel_event.is_set())

    @staticmethod
    def _cancelled_result() -> Dict[str, Any]:
        return {"ok": False, "cancelled": True, "error": "你刚刚打断了，我已经立刻停手。"}

    def _emit_progress(self, text: str) -> None:
        if self.progress_cb:
            self.progress_cb(strip_emoji(text))

    def start_popup_suppressor(self) -> None:
        if not self.cfg.get("desktop.suppress_promo_popups", True):
            return
        self._popup_stop.clear()
        self._popup_thread = threading.Thread(
            target=self._popup_guard_loop, name="shengban-popup-guard", daemon=True
        )
        self._popup_thread.start()

    def stop_popup_suppressor(self) -> None:
        self._popup_stop.set()

    def _popup_guard_loop(self) -> None:
        """细节 04：运行期间自动弱化右下角无关推广弹窗，防止强抢焦点。"""
        interval = float(self.cfg.get("desktop.popup_check_interval_sec", 2.0))
        sw = user32.GetSystemMetrics(0)
        sh = user32.GetSystemMetrics(1)
        while not self._popup_stop.is_set():
            time.sleep(interval)
            if self._popup_stop.is_set():
                break
            try:
                fg = win32gui.GetForegroundWindow()
                def _enum_cb(hwnd, _):
                    try:
                        if hwnd == fg or not win32gui.IsWindowVisible(hwnd):
                            return True
                        title = self._safe_window_title(hwnd)
                        if not title or "声伴" in title:
                            return True
                        tl = title.lower()
                        if any(h in tl for h in _PROMO_POPUP_HINTS):
                            l, t, r, b = win32gui.GetWindowRect(hwnd)
                            # 仅处理贴近右下角的中小推广弹窗，绝不误伤大主窗口
                            if (r - l) < sw * 0.45 and (b - t) < sh * 0.45 and l > sw * 0.45 and t > sh * 0.35:
                                win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
                                logger.info("已抑制右下角推广弹窗: %s", title)
                                self.bus.emit("popup_suppressed", title=title)
                    except Exception:
                        pass
                    return True
                user32.EnumWindows(_ENUM_WINDOWS_PROC(_enum_cb), 0)
            except Exception:
                pass

    @staticmethod
    def _safe_window_title(hwnd: int) -> str:
        """使用 GetWindowTextW 直接读取内核标题缓存，绝不因刚关闭或卡顿窗口阻塞超时。"""
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return buf.value.strip()
        except Exception:
            return ""

    def list_windows(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        def _cb(hwnd, _):
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = self._safe_window_title(hwnd)
                if not title or "声伴" in title:
                    return True
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                if not win32gui.IsIconic(hwnd) and ((r - l) < 120 or (b - t) < 80):
                    return True
                results.append({"hwnd": hwnd, "title": title, "rect": [l, t, r, b]})
            except Exception:
                pass
            return True
        try:
            user32.EnumWindows(_ENUM_WINDOWS_PROC(_cb), 0)
        except Exception as exc:
            logger.debug("EnumWindows 遇到瞬态窗口关闭警告（已忽略，已采集 %d 个窗口）: %s", len(results), exc)
        return results

    def _find_window(self, app_query: str) -> Optional[Dict[str, Any]]:
        q = app_query.strip().lower()
        if not q:
            return None
        keywords = [q]
        for alias, targets in _APP_ALIASES.items():
            if alias in q or q in alias:
                keywords.extend(targets)

        windows = self.list_windows()
        for kw in keywords:
            for w in windows:
                if kw in w["title"].lower():
                    return w
        # 兜底按进程名匹配（如新版微信 Weixin.exe 窗口标题可能仅显示联系人或为空壳）
        for w in windows:
            try:
                _, pid = win32process.GetWindowThreadProcessId(w["hwnd"])
                proc_name = self._get_process_name(pid).lower()
                if proc_name and any(kw in proc_name for kw in keywords):
                    return w
            except Exception:
                continue
        return None

    @staticmethod
    def _get_process_name(pid: int) -> str:
        try:
            hproc = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not hproc:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(260)
                size = wintypes.DWORD(260)
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                    return Path(buf.value).name
            finally:
                ctypes.windll.kernel32.CloseHandle(hproc)
        except Exception:
            pass
        return ""

    def clear_desktop(self, keep_hwnd: Optional[int] = None) -> Dict[str, Any]:
        """清屏防遮挡：把当前桌面上除目标窗口与声伴浮条外的无关窗口全部最小化收起（幂等不误切）。"""
        self._emit_progress("正在把无关窗口收起来，先把画面清干净")
        minimized = 0
        for w in self.list_windows():
            hwnd = w["hwnd"]
            title = w["title"]
            if keep_hwnd and hwnd == keep_hwnd:
                continue
            if "声伴" in title or title in ("Program Manager", "Taskbar", "Windows Input Experience"):
                continue
            try:
                if not win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
                    minimized += 1
            except Exception:
                continue
        time.sleep(0.18)
        return {
            "ok": True,
            "minimized_count": minimized,
            "summary": (
                f"已经把桌面上的 {minimized} 个无关窗口都收起来了，画面清干净啦。"
                if minimized > 0
                else "桌面已经很干净了，没有挡路的窗口。"
            ),
        }

    def close_app(self, app_query: str) -> Dict[str, Any]:
        """定向关闭指定软件窗口（通过精准句柄投递 WM_CLOSE，绝不误关无关窗口）。"""
        win = self._find_window(app_query)
        if not win:
            return {"ok": True, "summary": f"桌面上这会儿已经没有开着的《{app_query}》了。"}
        hwnd = win["hwnd"]
        title = _clean_window_title(win["title"])
        try:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            time.sleep(0.28)
        except Exception:
            pass
        if self._last_hwnd == hwnd:
            self._last_hwnd = None
        return {"ok": True, "closed": title, "summary": f"已经帮你把《{title}》关掉啦。"}

    def _get_start_apps(self) -> List[Dict[str, str]]:
        """缓存本机所有已安装应用（含 Microsoft Store / UWP / MSIX 应用如 Apple Music、设置、照片及传统软件）。"""
        if self._start_apps_cache is not None:
            return self._start_apps_cache
        apps: List[Dict[str, str]] = []
        try:
            ps = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            raw = (ps.stdout or "").strip()
            if raw:
                data = json.loads(raw)
                if isinstance(data, dict):
                    data = [data]
                for item in data:
                    name = str(item.get("Name") or "").strip()
                    appid = str(item.get("AppID") or "").strip()
                    if name and appid:
                        apps.append({"name": name, "appid": appid})
        except Exception as exc:
            logger.debug("Get-StartApps 查询跳过: %s", exc)
        self._start_apps_cache = apps
        return apps

    def _resolve_app_executable(self, app_query: str) -> Optional[str]:
        """多通道精准定位本机已安装软件（注册表 + 标准目录 + 桌面/开始菜单快捷方式 + Microsoft Store AppsFolder + PATH）。"""
        q = app_query.strip()
        ql = q.lower()
        keywords = [ql]
        canonical = ""
        for alias, targets in _APP_ALIASES.items():
            if alias in ql or ql in alias or any(t in ql for t in targets):
                canonical = alias
                keywords.extend(targets)
                break

        # 1. 注册表精准查询（重点兼容新版微信 4.0 Weixin 与经典 WeChat）
        if canonical == "微信" or any(k in ql for k in ("微信", "wechat", "weixin")):
            reg_probes = [
                (winreg.HKEY_CURRENT_USER, r"Software\Tencent\Weixin", "InstallPath", ("Weixin.exe",)),
                (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat", "InstallPath", ("WeChat.exe",)),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Weixin", "InstallLocation", ("Weixin.exe",)),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\WeChat", "InstallLocation", ("WeChat.exe",)),
            ]
            for root_k, sub, val_name, exe_names in reg_probes:
                try:
                    with winreg.OpenKey(root_k, sub) as k:
                        inst_dir, _ = winreg.QueryValueEx(k, val_name)
                        for exe_name in exe_names:
                            cand = Path(str(inst_dir)) / exe_name
                            if cand.exists():
                                return str(cand)
                except Exception:
                    continue

        if canonical == "steam" or "steam" in ql:
            for root_k, sub, val_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamExe"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(root_k, sub) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        cand = Path(str(val))
                        if cand.is_dir():
                            cand = cand / "steam.exe"
                        if cand.exists():
                            return str(cand)
                except Exception:
                    continue

        # 2. 预置常见安装目录或系统命令
        for cand_str in _APP_KNOWN_EXES.get(canonical, []):
            p = Path(cand_str)
            if p.exists():
                return str(p)
            which_path = shutil.which(cand_str)
            if which_path:
                return which_path

        # 3. 扫描桌面与开始菜单快捷方式（严格排除“卸载”快捷方式）
        shortcut_dirs = [
            Path.home() / "Desktop",
            Path(r"C:\Users\Public\Desktop"),
            Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
            Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        ]
        for d in shortcut_dirs:
            if not d.exists():
                continue
            try:
                for p in d.rglob("*.lnk"):
                    name_l = p.stem.lower()
                    if any(bad in name_l for bad in ("卸载", "uninstall", "修复", "repair")):
                        continue
                    if any(kw == name_l or kw in name_l for kw in keywords):
                        return str(p)
            except Exception:
                continue

        # 4. Windows StartApps (Microsoft Store / MSIX / UWP，如 Apple Music、设置、照片、Spotify)
        start_apps = self._get_start_apps()
        best_app = None
        best_score = 0.0
        for item in start_apps:
            name_l = item["name"].lower()
            if any(bad in name_l for bad in ("卸载", "uninstall", "修复", "repair")):
                continue
            for kw in keywords:
                sc = _fuzzy_score(kw, item["name"])
                if kw in item["appid"].lower():
                    sc = max(sc, 0.80)
                if sc > best_score:
                    best_score = sc
                    best_app = item
        if best_app and best_score >= 0.72:
            return f"shell:AppsFolder\\{best_app['appid']}"

        # 5. 直接尝试系统 PATH（如 notepad / calc / mspaint）
        if ql.endswith(".exe"):
            found = shutil.which(ql)
            if found:
                return found
        else:
            found = shutil.which(f"{ql}.exe")
            if found:
                return found
        return None

    def launch_or_focus_app(
        self,
        app_query: str,
        clear_screen: bool = True,
        scale_pct: int = 175,
    ) -> Dict[str, Any]:
        """先清屏去遮挡，再直接唤醒或启动本机已安装软件（支持 Win32/托盘微信 及 Microsoft Store 如 Apple Music）。"""
        q = (app_query or "").strip()
        if not q:
            return {"ok": False, "error": "您想打开哪个软件呢？跟我说一下软件名字就行。"}

        win = self._find_window(q)
        if clear_screen:
            self.clear_desktop(keep_hwnd=win["hwnd"] if win else None)

        launched_now = False
        if not win:
            target = self._resolve_app_executable(q)
            if not target:
                return {
                    "ok": False,
                    "error": f"我在电脑应用列表、开始菜单和常用目录里都没找到“{q}”，您确认一下它是不是还没安装，或者名字略有不同？",
                }
            self._emit_progress(f"正在清屏并启动或唤醒《{q}》")
            try:
                if target.startswith("shell:"):
                    subprocess.Popen(["explorer.exe", target])
                else:
                    os.startfile(target)
                launched_now = True
            except Exception as exc:
                try:
                    subprocess.Popen([target])
                    launched_now = True
                except Exception as exc2:
                    return {"ok": False, "error": f"启动《{q}》时失败了：{exc2 or exc}"}

            # 等待真实主窗口弹出（最多 10 秒，Store 应用如 Apple Music/Steam 冷启动约 3~8 秒）
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                time.sleep(0.28)
                win = self._find_window(q)
                if win:
                    break

        if not win:
            return {
                "ok": True,
                "launched": launched_now,
                "summary": f"已经把《{q}》拉起来了，可能还在加载，您稍等一两秒再让我帮您看界面就行。",
            }

        return self.focus_and_scale_window(
            app_query=q,
            scale_pct=scale_pct,
            clear_screen=False,
            allow_launch=False,
        )

    def _force_foreground(self, hwnd: int) -> None:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)

        fg_hwnd = win32gui.GetForegroundWindow()
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0
        target_tid = win32process.GetWindowThreadProcessId(hwnd)[0]

        attached_fg = False
        attached_tg = False
        try:
            if fg_tid and fg_tid != cur_tid:
                attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            if target_tid and target_tid != cur_tid:
                attached_tg = bool(user32.AttachThreadInput(cur_tid, target_tid, True))
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        finally:
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
            if attached_tg:
                user32.AttachThreadInput(cur_tid, target_tid, False)

    def focus_and_scale_window(
        self,
        app_query: str,
        scale_pct: int = 175,
        clear_screen: bool = True,
        allow_launch: bool = True,
    ) -> Dict[str, Any]:
        """置顶目标窗口、清屏免打扰聚焦，并按软件特性安全放大至 175%-200%（找不到时自动启动/唤醒）。"""
        win = self._find_window(app_query)
        if not win and allow_launch:
            return self.launch_or_focus_app(app_query, clear_screen=clear_screen, scale_pct=scale_pct)
        if not win:
            return {
                "ok": False,
                "error": f"暂时没在桌面上找到“{app_query}”窗口，您可以让我直接帮您启动它。",
            }

        hwnd = win["hwnd"]
        title = _clean_window_title(win["title"])
        if clear_screen:
            self.clear_desktop(keep_hwnd=hwnd)
        self._emit_progress(f"正在置顶《{title}》并调整至 {scale_pct}% 清晰识别视图")

        orig_rect = win32gui.GetWindowRect(hwnd)
        self._force_foreground(hwnd)
        time.sleep(0.18)

        # 将窗口规整居中放大占用 82% 屏幕空间（不修改全局 Windows 分辨率，防止图标错乱）
        sw = user32.GetSystemMetrics(0)
        sh = user32.GetSystemMetrics(1)
        new_w = int(sw * 0.82)
        new_h = int(sh * 0.78)
        new_x = (sw - new_w) // 2
        new_y = max(30, (sh - new_h) // 2 - 20)

        zoom_steps = 0
        scale_mode = "background_2x_ocr"
        tl = win["title"].lower()
        supports_ctrl_zoom = any(k in tl for k in ("chrome", "edge", "记事本", "notepad", "word", "excel"))

        try:
            win32gui.MoveWindow(hwnd, new_x, new_y, new_w, new_h, True)
            if supports_ctrl_zoom:
                if hwnd not in self._scaled_windows:
                    zoom_steps = 4 if scale_pct >= 175 else 2
                    for _ in range(zoom_steps):
                        pyautogui.hotkey("ctrl", "+")
                        time.sleep(0.05)
                scale_mode = f"foreground_zoom_{scale_pct}pct"
        except Exception as exc:
            logger.debug("窗口尺寸或内建缩放调整跳过: %s", exc)

        if hwnd not in self._scaled_windows:
            meta = {"hwnd": hwnd, "title": title, "orig_rect": list(orig_rect), "zoom_steps": zoom_steps}
            self._scaled_windows[hwnd] = meta
            self.snapshots.snapshot_window_scale(f"放大置顶《{title}》", meta)

        self._last_hwnd = hwnd
        self._last_app_title = title
        return {
            "ok": True,
            "hwnd": hwnd,
            "title": title,
            "scale_pct": scale_pct,
            "scale_mode": scale_mode,
            "summary": f"已经把无关窗口清干净并打开置顶了《{title}》，需要我帮您看看里面有什么吗？",
        }

    def _undo_window_scale(self, meta: Dict[str, Any]) -> str:
        hwnd = meta.get("hwnd")
        title = meta.get("title", "窗口")
        if hwnd and win32gui.IsWindow(hwnd):
            try:
                steps = int(meta.get("zoom_steps", 0))
                if steps > 0:
                    self._force_foreground(hwnd)
                    pyautogui.hotkey("ctrl", "0")
                rect = meta.get("orig_rect")
                if rect and len(rect) == 4:
                    l, t, r, b = rect
                    win32gui.MoveWindow(hwnd, l, t, max(200, r - l), max(150, b - t), True)
                self._scaled_windows.pop(hwnd, None)
            except Exception:
                pass
        return f"已恢复《{title}》的原窗口大小与缩放比例。"

    def restore_all_scaled_windows(self) -> None:
        try:
            for hwnd, meta in list(self._scaled_windows.items()):
                try:
                    self._undo_window_scale(meta)
                except Exception:
                    pass
        except Exception:
            pass

    @staticmethod
    def _capture_window_image_ex(hwnd: int, crop_box: Tuple[int, int, int, int]) -> Tuple[Optional[Image.Image], bool]:
        """抓取目标窗口画面：(图像, 是否为整窗PrintWindow未裁剪原图)，彻底消除二次裁剪 -36px 错位！"""
        try:
            img = ImageGrab.grab(bbox=crop_box)
            if img is not None:
                return img, False
        except Exception:
            pass
        try:
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            w, h = max(1, r - l), max(1, b - t)
            hdc = win32gui.GetWindowDC(hwnd)
            mfc_dc = win32ui.CreateDCFromHandle(hdc)
            save_dc = mfc_dc.CreateCompatibleDC()
            bmp = win32ui.CreateBitmap()
            bmp.CreateCompatibleBitmap(mfc_dc, w, h)
            save_dc.SelectObject(bmp)
            try:
                ok = user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
                if not ok:
                    ok = user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 0)
                if not ok:
                    return None, False
                bmpinfo = bmp.GetInfo()
                bmpstr = bmp.GetBitmapBits(True)
                img = Image.frombuffer(
                    "RGB",
                    (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                    bmpstr,
                    "raw",
                    "BGRX",
                    0,
                    1,
                )
                return img, True
            finally:
                win32gui.DeleteObject(bmp.GetHandle())
                save_dc.DeleteDC()
                mfc_dc.DeleteDC()
                win32gui.ReleaseDC(hwnd, hdc)
        except Exception:
            return None, False

    @classmethod
    def _capture_window_image(cls, hwnd: int, crop_box: Tuple[int, int, int, int]) -> Optional[Image.Image]:
        img, is_full = cls._capture_window_image_ex(hwnd, crop_box)
        if img is None:
            return None
        if is_full:
            wl, wt, _wr, _wb = win32gui.GetWindowRect(hwnd)
            rx0 = max(0, min(img.width - 10, crop_box[0] - wl))
            ry0 = max(0, min(img.height - 10, crop_box[1] - wt))
            rx1 = max(rx0 + 10, min(img.width, crop_box[2] - wl))
            ry1 = max(ry0 + 10, min(img.height, crop_box[3] - wt))
            img = img.crop((rx0, ry0, rx1, ry1))
        return img

    @staticmethod
    def _scroll_window_view(
        hwnd: int,
        l: int,
        t: int,
        r: int,
        b: int,
        dx: int = 0,
        dy: int = 0,
        x_frac: float = 0.50,
        y_frac: float = 0.55,
    ) -> None:
        """向目标窗口客户区指定位置发送柔和的多格滚轮事件（支持在聊天软件右侧正文区定点滑动）。"""
        cx = max(l + 40, min(r - 40, int(l + (r - l) * x_frac)))
        cy = max(t + 100, min(b - 40, int(t + (b - t) * y_frac)))
        lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)

        # 查找窗口内实际承接滚动的子句柄（如 Chromium Chrome_RenderWidgetHostHWND、Qt/WeChat 列表视图）
        target_hwnd = hwnd
        try:
            children: List[Tuple[str, int]] = []
            def _enum_child(ch, _):
                try:
                    if win32gui.IsWindowVisible(ch):
                        cl, ct, cr, cb = win32gui.GetWindowRect(ch)
                        if cl <= cx <= cr and ct <= cy <= cb and (cr - cl) > 150 and (cb - ct) > 120:
                            cls_name = win32gui.GetClassName(ch) or ""
                            children.append((cls_name, ch))
                except Exception:
                    pass
                return True
            win32gui.EnumChildWindows(hwnd, _enum_child, None)
            if children:
                preferred = [ch for cls, ch in children if any(k in cls for k in ("RenderWidgetHost", "WebView", "Scroll", "List", "Edit"))]
                target_hwnd = preferred[0] if preferred else children[-1][1]
        except Exception:
            pass

        # 仅当目标窗口确为前台焦点时才发物理滚轮，否则直发窗口消息避免误滚别的窗口
        use_mouse = (win32gui.GetForegroundWindow() == hwnd)
        if use_mouse:
            try:
                pyautogui.moveTo(cx, cy, duration=0.0)
                time.sleep(0.03)
            except Exception:
                use_mouse = False

        if dx != 0:
            step = 120 if dx > 0 else -120
            notches = max(1, min(10, abs(int(dx)) // 120))
            wparam = ((step & 0xFFFF) << 16)
            for _ in range(notches):
                if use_mouse:
                    try:
                        win32api.mouse_event(_MOUSEEVENTF_HWHEEL, 0, 0, step, 0)
                    except Exception:
                        pass
                else:
                    try:
                        win32gui.PostMessage(target_hwnd, 0x020E, wparam, lparam)  # WM_MOUSEHWHEEL
                    except Exception:
                        pass
                time.sleep(0.025)

        if dy != 0:
            step = 120 if dy > 0 else -120
            notches = max(1, min(10, abs(int(dy)) // 120))
            wparam = ((step & 0xFFFF) << 16)
            for _ in range(notches):
                if use_mouse:
                    try:
                        win32api.mouse_event(_MOUSEEVENTF_WHEEL, 0, 0, step, 0)
                    except Exception:
                        pass
                else:
                    try:
                        win32gui.PostMessage(target_hwnd, 0x020A, wparam, lparam)  # WM_MOUSEWHEEL
                    except Exception:
                        pass
                time.sleep(0.025)

    def _ocr_region_boxes_with_image(
        self,
        hwnd: int,
        crop_box: Tuple[int, int, int, int],
        scale: float = 1.5,
    ) -> Tuple[List[Tuple[str, int, int, int, int, int, int]], Optional[Image.Image]]:
        """对指定屏幕矩形做快速 OCR，返回 ((text, cx, cy, left, top, right, bottom)列表, 对齐后原图)。"""
        shot = self._capture_window_image(hwnd, crop_box)
        if shot is None:
            return [], None

        if scale != 1.0:
            upscaled = shot.resize(
                (max(16, int(shot.width * scale)), max(16, int(shot.height * scale))),
                Image.Resampling.BICUBIC,
            )
        else:
            upscaled = shot
        ocr_boxes = self.ocr.recognize(upscaled)
        rows: List[Tuple[str, int, int, int, int, int, int]] = []
        for ob in ocr_boxes:
            txt = _URL_PATTERN.sub("", strip_emoji(ob.text)).strip()
            if not txt or _is_chrome_noise(txt):
                continue
            bl, bt, br, bb = ob.bbox
            sx0 = crop_box[0] + int(bl / scale)
            sy0 = crop_box[1] + int(bt / scale)
            sx1 = crop_box[0] + int(br / scale)
            sy1 = crop_box[1] + int(bb / scale)
            cx = (sx0 + sx1) // 2
            cy = (sy0 + sy1) // 2
            rows.append((txt, cx, cy, sx0, sy0, sx1, sy1))
        rows.sort(key=lambda item: (item[4] // 16, item[3]))
        return rows, shot

    def _ocr_region_boxes(
        self,
        hwnd: int,
        crop_box: Tuple[int, int, int, int],
        scale: float = 1.5,
    ) -> List[Tuple[str, int, int, int, int, int, int]]:
        rows, _shot = self._ocr_region_boxes_with_image(hwnd, crop_box, scale=scale)
        return rows

    @staticmethod
    def _refine_ocr_subbox_x(query: str, full_text: str, box_left: int, box_right: int) -> int:
        """当 OCR 把横排多个导航词粘成一条框（如“商店 库 社区 SYSTEMSMO”）时，按字符视觉宽度比例算出子串真实横坐标。"""
        if box_right <= box_left or not query or not full_text:
            return (box_left + box_right) // 2
        idx = full_text.lower().find(query.lower().strip())
        if idx < 0:
            return (box_left + box_right) // 2

        def _char_w(ch: str) -> float:
            if ch.isspace():
                return 0.85
            if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u30ff":
                return 2.0
            return 1.15

        weights = [_char_w(ch) for ch in full_text]
        total_w = sum(weights)
        if total_w <= 0:
            return (box_left + box_right) // 2
        start_w = sum(weights[:idx])
        mid_w = start_w + sum(weights[idx : idx + len(query)]) * 0.5
        ratio = max(0.05, min(0.95, mid_w / total_w))
        return int(box_left + (box_right - box_left) * ratio)

    @staticmethod
    def _in_region(
        cx: int,
        cy: int,
        l: int,
        t: int,
        r: int,
        b: int,
        region: str = "any",
        is_browser: bool = False,
    ) -> bool:
        """空间围栏校验：避免 region='main' 误点顶部浏览器标签栏/软件顶栏/左侧导航栏。"""
        reg = (region or "any").strip().lower()
        if reg in ("", "any", "all"):
            return True
        win_w = max(1, r - l)
        win_h = max(1, b - t)
        rx = (cx - l) / float(win_w)
        ry = (cy - t) / float(win_h)
        dy = cy - t
        if reg in ("left", "sidebar"):
            return rx <= 0.34
        if reg == "top":
            return ry <= 0.24
        if reg == "main":
            if rx < 0.16:
                return False
            # 严禁点到窗口最顶部标签栏（尤其是浏览器 TabItem，y 通常 < 62px）
            if dy < (72 if is_browser else 44):
                return False
            return True
        if reg in ("right", "chat"):
            return rx >= 0.16 and dy >= 44
        return True

    @staticmethod
    def _run_uia_with_timeout(fn: Callable[[], Any], timeout_sec: float = 3.5) -> Any:
        """在独立 STA COM 线程中运行 pywinauto UIA，硬性限时防止 WinUI3/Qt/Electron 底层 C++ COM 卡死主管道！"""
        result_box: Dict[str, Any] = {"val": None}

        def _worker() -> None:
            import pythoncom
            pythoncom.CoInitialize()
            try:
                result_box["val"] = fn()
            except Exception as exc:
                logger.debug("UIA 工作线程异常（自动降级 OCR）: %s", exc)
            finally:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

        th = threading.Thread(target=_worker, name="shengban-uia-worker", daemon=True)
        th.start()
        th.join(timeout=timeout_sec)
        if th.is_alive():
            logger.info("UIA 遍历超过 %.1fs，立即跳过并由视觉 OCR 接管防卡死", timeout_sec)
        return result_box["val"]

    def _scan_viewport_once(
        self,
        hwnd: int,
        title: str,
        l: int,
        t: int,
        r: int,
        b: int,
        sw: int,
        sensitive_kws: List[str],
        force_ocr: bool,
        elements: List[DesktopElement],
        content_blocks: List[str],
        seen_names: set,
        seen_blocks: set,
        max_elements: int = 80,
        max_content_chars: int = 3600,
    ) -> Tuple[int, bool]:
        """扫描当前可视画面一屏：COM 限时防卡死 + 空间分栏防侧边栏挤占 + 主内容区自动智能 OCR 补位。"""
        added = 0
        used_ocr = False
        cur_chars = sum(len(x) for x in content_blocks)
        win_w = max(1, r - l)
        main_blocks_added = 0
        sidebar_elem_count = 0

        # Layer 1: 带硬限时与独立 COM 初始化的深度空间优先 Windows UIA
        if not force_ocr:
            def _collect_uia() -> List[Tuple[str, str, int, int, bool]]:
                from pywinauto import Application
                out: List[Tuple[str, str, int, int, bool]] = []
                app = Application(backend="uia").connect(handle=hwnd, timeout=1.8)
                dlg = app.window(handle=hwnd)
                action_types = {
                    "Button", "Edit", "ListItem", "TabItem", "MenuItem",
                    "Hyperlink", "CheckBox", "TreeItem", "ComboBox", "Group",
                }
                text_types = {"Text", "Document", "DataItem"}
                deadline = time.monotonic() + 2.6
                for idx_c, ctrl in enumerate(dlg.descendants()):
                    if idx_c > 800 or time.monotonic() > deadline:
                        break
                    try:
                        ctype = ctrl.element_info.control_type or ""
                        if ctype not in action_types and ctype not in text_types:
                            continue
                        raw_txt = strip_emoji(
                            (ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip()
                        )
                        if not raw_txt or _is_chrome_noise(raw_txt):
                            continue
                        clean_txt = _URL_PATTERN.sub("", raw_txt).strip()
                        if not clean_txt:
                            continue
                        rect = ctrl.rectangle()
                        if rect.width() < 6 or rect.height() < 6:
                            continue
                        cx = (rect.left + rect.right) // 2
                        cy = (rect.top + rect.bottom) // 2
                        in_main = ((cx - l) / float(win_w)) >= 0.26
                        out.append((ctype, clean_txt, cx, cy, in_main))
                    except Exception:
                        continue
                return out

            uia_rows = self._run_uia_with_timeout(_collect_uia, timeout_sec=3.5) or []
            for ctype, clean_txt, cx, cy, in_main_pane in uia_rows:
                if len(elements) >= max_elements and cur_chars >= max_content_chars:
                    break
                if ctype in ("Text", "Document", "DataItem") or (ctype == "ListItem" and len(clean_txt) >= 18 and in_main_pane):
                    if len(clean_txt) >= 3 and clean_txt not in seen_blocks and cur_chars < max_content_chars:
                        seen_blocks.add(clean_txt)
                        snippet = clean_txt[:280]
                        content_blocks.append(snippet)
                        cur_chars += len(snippet)
                        added += 1
                        if in_main_pane:
                            main_blocks_added += 1
                    if ctype in ("Text", "Document", "DataItem"):
                        continue
                if ctype == "Group" and len(clean_txt) < 3:
                    continue
                if not in_main_pane and sidebar_elem_count >= 45:
                    continue
                if len(elements) >= max_elements or len(clean_txt) > 64 or clean_txt in seen_names:
                    continue
                seen_names.add(clean_txt)
                if not in_main_pane:
                    sidebar_elem_count += 1
                elements.append(
                    DesktopElement(
                        index=len(elements) + 1,
                        name=clean_txt,
                        control_type=ctype,
                        source="uia",
                        center_x=cx,
                        center_y=cy,
                        x_ratio=round(cx / float(sw), 3),
                        sensitive=any(sk in clean_txt for sk in sensitive_kws),
                    )
                )
                added += 1

        # Layer 2: 强制 OCR / 整体控件稀少 / 主内容区（如微信右侧聊天泡泡、Apple Music 卡片）缺乏 UIA 正文时自动补位
        is_chat_win = any(h in title.lower() for h in _CHAT_APP_HINTS)
        need_full_ocr = force_ocr or (len(elements) < 4 and len(content_blocks) < 2)
        need_main_pane_ocr = (not need_full_ocr) and (main_blocks_added < 3) and (win_w >= 420) and ((b - t) >= 240)

        if need_full_ocr or need_main_pane_ocr:
            used_ocr = True
            self._emit_progress(
                f"正在看清《{title}》里的文字内容"
            )
            try:
                crop_box = (max(0, l), max(0, t), max(l + 100, r), max(t + 100, b))
                rows = self._ocr_region_boxes(hwnd, crop_box, scale=1.5)
                chat_split_rel = 0.165 if is_chat_win else 0.0
                for txt, cx, cy, sx0, _sy0, sx1, _sy1 in rows:
                    if len(elements) >= max_elements and cur_chars >= max_content_chars:
                        break
                    rel_x = (cx - l) / float(win_w)
                    # 微信/聊天窗口左侧会话列表预览绝不能混入右侧真实聊天正文 content_blocks（兼容超宽窗 divider≈0.16）
                    in_chat_main = (not is_chat_win) or (rel_x >= chat_split_rel and (cy - t) > int((b - t) * 0.11))
                    if in_chat_main and len(txt) >= 10 and txt not in seen_blocks and cur_chars < max_content_chars:
                        seen_blocks.add(txt)
                        snippet = txt[:240]
                        content_blocks.append(snippet)
                        cur_chars += len(snippet)
                        added += 1

                    # 若 OCR 把横排多个短导航词粘在一起（如“商店 库 社区 SYSTEMSMO”），自动按字宽切片拆成独立可点元素
                    sub_tokens = txt.split() if (" " in txt and 2 <= len(txt.split()) <= 5 and len(txt) <= 32) else []
                    if sub_tokens and all(len(st) <= 12 for st in sub_tokens):
                        for st in sub_tokens:
                            if len(st) <= 1 and not ("\u4e00" <= st <= "\u9fff"):
                                continue
                            if st in seen_names or len(elements) >= max_elements:
                                continue
                            sub_cx = self._refine_ocr_subbox_x(st, txt, sx0, sx1)
                            seen_names.add(st)
                            elements.append(
                                DesktopElement(
                                    index=len(elements) + 1,
                                    name=st,
                                    control_type="OCRText",
                                    source="ocr",
                                    center_x=sub_cx,
                                    center_y=cy,
                                    x_ratio=round(sub_cx / float(sw), 3),
                                    sensitive=any(sk in st for sk in sensitive_kws),
                                )
                            )
                            added += 1
                    elif len(txt) <= 44 and txt not in seen_names and len(elements) < max_elements:
                        seen_names.add(txt)
                        elements.append(
                            DesktopElement(
                                index=len(elements) + 1,
                                name=txt,
                                control_type="OCRText",
                                source="ocr",
                                center_x=cx,
                                center_y=cy,
                                x_ratio=round(cx / float(sw), 3),
                                sensitive=any(sk in txt for sk in sensitive_kws),
                            )
                        )
                        added += 1
            except Exception as exc:
                logger.warning("OCR 补位识别失败: %s", exc)

        return added, used_ocr

    def _window_thumb(self, hwnd: int, l: int, t: int, r: int, b: int) -> Optional[Any]:
        """生成窗口客户区 48x32 灰度缩略图，用于精准判断滑动后画面是否真实移动（区分空白间隔与真正到底）。"""
        try:
            import numpy as np
            crop_box = (max(0, l), max(0, t), max(l + 50, r), max(t + 50, b))
            im = self._capture_window_image(hwnd, crop_box)
            if im is None:
                return None
            # 裁剪掉顶部标题栏区域，专注客户区变动
            w, h = im.size
            body = im.crop((0, min(h - 1, int(h * 0.16)), w, h))
            return np.asarray(body.convert("L").resize((48, 32)), dtype=np.float32)
        except Exception:
            return None

    @staticmethod
    def _thumbs_moved(t1: Optional[Any], t2: Optional[Any]) -> bool:
        if t1 is None or t2 is None:
            return False
        try:
            import numpy as np
            # 白底文档/聊天页大面积是纯白，按“显著变化像素占比 >= 0.5%”判断远比全局均值灵敏可靠
            changed_ratio = float(np.mean(np.abs(t1 - t2) > 10.0))
            return changed_ratio >= 0.005
        except Exception:
            return False

    def inspect_window_elements(
        self,
        app_query: str = "",
        force_ocr: bool = False,
        sweep_scroll: Optional[bool] = None,
        target_hwnd: Optional[int] = None,
    ) -> Dict[str, Any]:
        """双层控件与正文识别：放大后自动上下左右多屏巡航滑动读全全部内容，滤除外壳噪音与网址并复位。"""
        if target_hwnd and win32gui.IsWindow(target_hwnd):
            hwnd = int(target_hwnd)
        elif app_query:
            # 若目标窗口已是刚聚焦的活动窗口且未被最小化，直接读取无需重复清屏/缩放浪费时间
            existing = self._find_window(app_query)
            if existing and existing["hwnd"] == self._last_hwnd and not win32gui.IsIconic(existing["hwnd"]):
                hwnd = existing["hwnd"]
                self._force_foreground(hwnd)
            else:
                res = self.focus_and_scale_window(app_query, scale_pct=int(self.cfg.get("desktop.scale_target_pct", 175)))
                if not res.get("ok"):
                    return res
                hwnd = res.get("hwnd")
                if not hwnd:
                    again = self._find_window(app_query)
                    hwnd = again["hwnd"] if again else None
                if not hwnd:
                    return {"ok": True, "title": app_query, "summary": res.get("summary", f"《{app_query}》还在启动中，稍等一下再读界面。")}
        else:
            hwnd = win32gui.GetForegroundWindow()
            fg_title = self._safe_window_title(hwnd) if hwnd else ""
            if not hwnd or not win32gui.IsWindow(hwnd) or not fg_title or "声伴" in fg_title or fg_title in ("Program Manager", "Taskbar"):
                if self._last_hwnd and win32gui.IsWindow(self._last_hwnd) and "声伴" not in self._safe_window_title(self._last_hwnd):
                    hwnd = self._last_hwnd
                else:
                    wins = self.list_windows()
                    hwnd = wins[0]["hwnd"] if wins else hwnd

        if not hwnd or not win32gui.IsWindow(hwnd):
            return {"ok": False, "error": "现在桌面好像没有打开的软件窗口。"}

        raw_title = (self._safe_window_title(hwnd) or "当前窗口").strip()
        title = _clean_window_title(raw_title)
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        sw = max(1, user32.GetSystemMetrics(0))
        self._emit_progress(f"正在读取《{title}》页面内容与可操作选项")

        elements: List[DesktopElement] = []
        content_blocks: List[str] = []
        seen_names: set = set()
        seen_blocks: set = set()
        sensitive_kws = self.cfg.sensitive_keywords

        # 1. 首屏（左上基准视口）识别
        _, used_ocr = self._scan_viewport_once(
            hwnd, title, l, t, r, b, sw, sensitive_kws, force_ocr,
            elements, content_blocks, seen_names, seen_blocks,
        )

        # 2. 多屏巡航策略：默认单屏极速读（1~3s 防多步操作超时）；显式 sweep_scroll=True 时按应用类型智能巡航，严格限时 14 秒
        do_sweep = bool(sweep_scroll) if sweep_scroll is not None else False
        swept_views = 1
        had_horizontal_overflow = False
        had_vertical_overflow = False
        is_chat_app = any(h in raw_title.lower() or h in title.lower() for h in _CHAT_APP_HINTS)

        if do_sweep and (r - l) >= 240 and (b - t) >= 180:
            self._force_foreground(hwnd)
            sweep_deadline = time.monotonic() + 14.0
            h_step = 480
            v_step = 480

            if is_chat_app:
                # 聊天软件（微信/QQ/飞书/钉钉）：最新消息在最底，往上看历史需在右侧正文区（x=68%）向上滚 1~2 屏再滚回最新底端
                self._emit_progress(f"正在在《{title}》右侧聊天区向上轻翻查看更早消息")
                up_steps = 0
                prev_thumb = self._window_thumb(hwnd, l, t, r, b)
                for _ in range(2):
                    if time.monotonic() > sweep_deadline:
                        break
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=v_step, x_frac=0.68, y_frac=0.45)
                    time.sleep(0.25)
                    cur_thumb = self._window_thumb(hwnd, l, t, r, b)
                    moved_u = self._thumbs_moved(prev_thumb, cur_thumb)
                    up_steps += 1
                    if not moved_u and prev_thumb is not None:
                        break
                    prev_thumb = cur_thumb
                    added_u, ocr_u = self._scan_viewport_once(
                        hwnd, title, l, t, r, b, sw, sensitive_kws, force_ocr or used_ocr,
                        elements, content_blocks, seen_names, seen_blocks,
                    )
                    used_ocr = used_ocr or ocr_u
                    swept_views += 1
                    if added_u > 0 or moved_u:
                        had_vertical_overflow = True
                    else:
                        break
                # 滚回最新消息底部
                for _ in range(up_steps + 1):
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-v_step, x_frac=0.68, y_frac=0.45)
                    time.sleep(0.10)
            else:
                self._emit_progress(f"窗口已放大，正在上下左右轻滑《{title}》读全溢出内容")
                # 2a. 先向右横滑探测右侧是否因放大而溢出（最多 3 步，画面未移动即停下并回左）
                right_steps = 0
                prev_thumb = self._window_thumb(hwnd, l, t, r, b)
                for _ in range(3):
                    if time.monotonic() > sweep_deadline:
                        break
                    self._scroll_window_view(hwnd, l, t, r, b, dx=h_step, dy=0)
                    time.sleep(0.24)
                    cur_thumb = self._window_thumb(hwnd, l, t, r, b)
                    moved = self._thumbs_moved(prev_thumb, cur_thumb)
                    right_steps += 1
                    if not moved and prev_thumb is not None:
                        break
                    prev_thumb = cur_thumb
                    added_r, ocr_r = self._scan_viewport_once(
                        hwnd, title, l, t, r, b, sw, sensitive_kws, force_ocr or used_ocr,
                        elements, content_blocks, seen_names, seen_blocks,
                    )
                    used_ocr = used_ocr or ocr_r
                    swept_views += 1
                    if added_r > 0 or moved:
                        had_horizontal_overflow = True
                    if added_r == 0 and not moved:
                        break
                for _ in range(right_steps + 1):
                    self._scroll_window_view(hwnd, l, t, r, b, dx=-h_step, dy=0)
                    time.sleep(0.14)
                time.sleep(0.25)

                # 2b. 再向下纵滑读取下方内容（最多 4 步）
                down_steps = 0
                prev_v_thumb = self._window_thumb(hwnd, l, t, r, b)
                for _ in range(4):
                    if time.monotonic() > sweep_deadline:
                        break
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-v_step)
                    time.sleep(0.25)
                    cur_v_thumb = self._window_thumb(hwnd, l, t, r, b)
                    moved_v = self._thumbs_moved(prev_v_thumb, cur_v_thumb)
                    down_steps += 1
                    if not moved_v and prev_v_thumb is not None:
                        break
                    prev_v_thumb = cur_v_thumb
                    added_d, ocr_d = self._scan_viewport_once(
                        hwnd, title, l, t, r, b, sw, sensitive_kws, force_ocr or used_ocr,
                        elements, content_blocks, seen_names, seen_blocks,
                    )
                    used_ocr = used_ocr or ocr_d
                    swept_views += 1
                    if added_d > 0 or moved_v:
                        had_vertical_overflow = True
                        if had_horizontal_overflow and time.monotonic() < sweep_deadline:
                            self._scroll_window_view(hwnd, l, t, r, b, dx=h_step, dy=0)
                            time.sleep(0.24)
                            self._scan_viewport_once(
                                hwnd, title, l, t, r, b, sw, sensitive_kws, force_ocr or used_ocr,
                                elements, content_blocks, seen_names, seen_blocks,
                            )
                            swept_views += 1
                            for _ in range(2):
                                self._scroll_window_view(hwnd, l, t, r, b, dx=-h_step, dy=0)
                                time.sleep(0.14)
                            time.sleep(0.20)
                            prev_v_thumb = self._window_thumb(hwnd, l, t, r, b)
                    if added_d == 0 and not moved_v:
                        break

                # 2c. 读完平滑滚回顶部原点
                for _ in range(down_steps + 2):
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=v_step)
                    time.sleep(0.08)

        self._last_hwnd = hwnd
        self._last_app_title = title
        self._last_elements = elements

        # 结构化版面分栏视图：让大模型真正看懂软件的 2D 布局（左栏导航/顶栏工具/右侧主正文/右侧主卡片按钮）
        win_w = max(1, r - l)
        win_h = max(1, b - t)
        split_rel = 0.165 if is_chat_app else 0.26
        left_sidebar: List[Dict[str, Any]] = []
        top_bar: List[Dict[str, Any]] = []
        main_actions: List[Dict[str, Any]] = []
        for e in elements:
            rel_x = (e.center_x - l) / float(win_w)
            rel_y = (e.center_y - t) / float(win_h)
            brief_item = {"index": e.index, "name": e.name, "type": e.control_type}
            if rel_y < 0.11:
                top_bar.append(brief_item)
            elif rel_x < split_rel:
                left_sidebar.append(brief_item)
            else:
                main_actions.append(brief_item)

        # 用自然交谈口语完整总结当前画面（废除 130 字短截断，支持多段重点与“接着念”续读）
        clean_blocks: List[str] = []
        for blk in content_blocks:
            btxt = strip_emoji(str(blk or "")).strip()
            if btxt and btxt != title and btxt not in clean_blocks:
                clean_blocks.append(btxt)

        spoken_blocks: List[str] = []
        char_budget = 340
        used_chars = 0
        for blk in clean_blocks:
            if spoken_blocks and used_chars + len(blk) > char_budget:
                break
            spoken_blocks.append(blk)
            used_chars += len(blk)
        remaining_blocks = clean_blocks[len(spoken_blocks):]
        self._remaining_blocks = remaining_blocks
        self._last_read_ts = time.time()

        parts: List[str] = [f"现在屏幕最前面开着的是《{title}》。"]
        if swept_views > 1:
            parts.append("我刚上下左右帮你滑了一圈看全了，")
        if spoken_blocks:
            joined_body = "；".join(spoken_blocks)
            parts.append(f"里面的主要内容有：{joined_body}。")
        if main_actions:
            act_names = [m["name"] for m in main_actions[:6] if len(m["name"]) >= 2 and m["name"] not in "".join(spoken_blocks)]
            if act_names and len("".join(parts)) < 260:
                parts.append(f"界面上主要能点的选项有：{'、'.join(act_names)}。")
        elif not spoken_blocks and elements:
            top_desc = "、".join(e.name for e in elements[:8])
            parts.append(f"画面上主要能看到：{'、'.join(top_desc.split('、'))}。")
        if remaining_blocks:
            parts.append(f"后面还有大概 {len(remaining_blocks)} 段内容没念完，想让我接着往下念说一声就行。")
        summary = "".join(parts)

        return {
            "ok": True,
            "title": title,
            "used_ocr": used_ocr,
            "swept_views": swept_views,
            "had_horizontal_overflow": had_horizontal_overflow,
            "had_vertical_overflow": had_vertical_overflow,
            "remaining_count": len(remaining_blocks),
            "needs_llm_summary": True,
            "llm_context": {
                "scene": "桌面软件窗口",
                "window_title": title,
                "left_sidebar": [x["name"] for x in left_sidebar[:14] if x.get("name")],
                "top_bar": [x["name"] for x in top_bar[:10] if x.get("name")],
                "main_content": spoken_blocks[:16],
                "main_actions": [x["name"] for x in main_actions[:14] if x.get("name")],
                "remaining_block_count": len(remaining_blocks),
            },
            "layout": {
                "left_sidebar": left_sidebar[:40],
                "top_bar": top_bar[:16],
                "main_content": content_blocks[:32],
                "main_actions": main_actions[:32],
            },
            "content_blocks": content_blocks,
            "elements": [asdict(e) for e in elements],
            "summary": summary,
        }

    @staticmethod
    def _is_window_cloaked(hwnd: int) -> bool:
        try:
            cloaked = ctypes.c_int(0)
            res = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_uint(14),  # DWMWA_CLOAKED
                ctypes.byref(cloaked),
                ctypes.sizeof(cloaked),
            )
            return res == 0 and cloaked.value != 0
        except Exception:
            return False

    @staticmethod
    def _friendly_item_label(path_obj: Path) -> str:
        name = strip_emoji(path_obj.name).strip()
        if path_obj.is_dir():
            return name
        ext = path_obj.suffix.lower()
        stem = strip_emoji(path_obj.stem).strip()
        if ext in (".lnk", ".url", ".exe", ".bat", ".cmd"):
            if "run_shengban" in stem.lower():
                return "启动声伴程序"
            return stem
        if ext in (".py", ".pyc", ".json", ".yaml", ".yml", ".ini", ".log"):
            return stem
        if ext in (".docx", ".doc"):
            return f"{stem}（文字文档）"
        if ext in (".xlsx", ".xls", ".csv"):
            return f"{stem}（表格）"
        if ext == ".pdf":
            return f"{stem}（文档）"
        if ext in (".md", ".txt"):
            return f"{stem}（说明记录）"
        return stem or name

    def _inspect_explorer_windows_fast(self) -> Dict[int, Dict[str, Any]]:
        """0.1 秒通过 Windows 原生 Shell.Application 直读所有打开的看文件窗口（当前文件夹路径与内部目录）。"""
        out: Dict[int, Dict[str, Any]] = {}
        try:
            import urllib.parse
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            try:
                shell = win32com.client.Dispatch("Shell.Application")
                wins = shell.Windows()
                for i in range(wins.Count):
                    try:
                        w = wins.Item(i)
                        hwnd = int(getattr(w, "HWND", 0) or 0)
                        if not hwnd:
                            continue
                        loc_name = strip_emoji(str(getattr(w, "LocationName", "") or "")).strip()
                        loc_url = str(getattr(w, "LocationURL", "") or "").strip()
                        folder_path = ""
                        if loc_url.lower().startswith("file:///"):
                            folder_path = urllib.parse.unquote(loc_url[8:]).replace("/", "\\")
                        subfolders: List[str] = []
                        files: List[str] = []
                        if folder_path and Path(folder_path).is_dir():
                            skip_names = {"__pycache__", ".git", ".venv", ".opencode", ".codeartsdoer", "node_modules", "desktop.ini"}
                            for item in sorted(Path(folder_path).iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                                nl = item.name.lower()
                                if item.name.startswith((".", "~$")) or nl in skip_names or nl.endswith((".pyc", ".tmp")):
                                    continue
                                label = self._friendly_item_label(item)
                                if item.is_dir():
                                    subfolders.append(label)
                                else:
                                    files.append(label)
                        out[hwnd] = {
                            "hwnd": hwnd,
                            "folder_name": loc_name or (Path(folder_path).name if folder_path else "文件夹"),
                            "folder_path": folder_path,
                            "subfolders": subfolders[:12],
                            "files": files[:14],
                            "total_subfolders": len(subfolders),
                            "total_files": len(files),
                        }
                    except Exception:
                        continue
            finally:
                pythoncom.CoUninitialize()
        except Exception as exc:
            logger.debug("Shell.Application 读取文件窗口降级: %s", exc)
        return out

    def _read_explorer_left_sidebar(self, hwnd: int) -> List[str]:
        """1.8 秒限时 UIA 专读文件窗口左侧常用导航列表（桌面、下载、文档、此电脑、各磁盘等）。"""
        def _collect() -> List[str]:
            from pywinauto import Application

            l, _t, r, _b = win32gui.GetWindowRect(hwnd)
            win_w = max(1, r - l)
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.2)
            dlg = app.window(handle=hwnd)
            items: List[str] = []
            seen = set()
            deadline = time.monotonic() + 1.6
            for idx, ctrl in enumerate(dlg.descendants()):
                if idx > 360 or time.monotonic() > deadline or len(items) >= 14:
                    break
                try:
                    ctype = ctrl.element_info.control_type or ""
                    if ctype not in ("TreeItem", "ListItem"):
                        continue
                    rect = ctrl.rectangle()
                    if rect.width() < 8 or rect.height() < 8:
                        continue
                    cx = (rect.left + rect.right) // 2
                    if ((cx - l) / float(win_w)) > 0.34:
                        continue
                    txt = strip_emoji((ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip())
                    txt = re.sub(r"\s*（已固定）|\s*\(已固定\)", "", txt).strip()
                    if not txt or len(txt) > 24 or txt in seen or _is_chrome_noise(txt):
                        continue
                    seen.add(txt)
                    items.append(txt)
                except Exception:
                    continue
            return items

        res = self._run_uia_with_timeout(_collect, timeout_sec=2.0) or []
        return list(res)

    def _describe_visible_windows(self, explorer_map: Dict[int, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """枚举当前屏幕上所有真正看得见（未最小化、未隐藏）的窗口，并翻译为普通人听得懂的角色。"""
        fg_hwnd = win32gui.GetForegroundWindow()
        wins: List[Dict[str, Any]] = []
        skip_titles = {
            "Program Manager", "Taskbar", "Windows 输入体验", "Windows Input Experience",
            "Default IME", "MSCTFIME UI", "NVIDIA GeForce Overlay", "Microsoft Text Input Application",
        }

        def _cb(hwnd, _):
            try:
                if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
                    return True
                if self._is_window_cloaked(hwnd):
                    return True
                title = self._safe_window_title(hwnd)
                if not title or title in skip_titles:
                    return True
                cls_name = (win32gui.GetClassName(hwnd) or "").strip()
                if cls_name in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                    return True
                l, t, r, b = win32gui.GetWindowRect(hwnd)
                if (r - l) < 160 or (b - t) < 100:
                    return True

                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                proc = self._get_process_name(pid).lower()
                tl = title.lower()

                is_console = proc in ("cmd.exe", "conhost.exe", "powershell.exe", "windowsterminal.exe") or cls_name in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS")
                # 排除声伴自身悬浮条（但保留运行声伴的黑色命令行小窗，让盲人知道黑框在干嘛！）
                if "声伴" in title and not is_console:
                    return True

                is_shengban_runner = is_console and (
                    "声伴" in title or "shengban" in tl or "run_shengban" in tl or "app.main" in tl or "cmd" in tl or "命令提示符" in title
                )
                is_explorer = (hwnd in explorer_map) or (cls_name == "CabinetWClass")
                is_browser = proc in ("chrome.exe", "msedge.exe", "firefox.exe") or any(
                    k in tl for k in ("google chrome", "microsoft edge", " - chrome", " - edge")
                )

                if is_shengban_runner:
                    plain_role = "运行声伴的黑色小窗口"
                    plain_note = "正在运行声伴程序，平时不用管它"
                elif is_explorer:
                    exp = explorer_map.get(hwnd) or {}
                    fname = exp.get("folder_name") or _clean_window_title(title)
                    plain_role = "看电脑文件的窗口"
                    plain_note = f"当前打开了“{fname}”这个文件夹"
                elif is_browser:
                    plain_role = "上网用的浏览器"
                    plain_note = f"停在《{_clean_window_title(title)}》这一页"
                elif proc in ("weixin.exe", "wechat.exe") or "微信" in title:
                    plain_role = "微信聊天窗口"
                    plain_note = "可以查看好友发来的消息"
                elif proc == "applemusic.exe" or "apple music" in tl or "苹果音乐" in title:
                    plain_role = "听歌的音乐窗口"
                    plain_note = "可以选歌单放歌"
                elif proc in ("winword.exe", "wps.exe"):
                    plain_role = "看文字文档的窗口"
                    plain_note = f"打开着《{_clean_window_title(title)}》"
                elif proc in ("excel.exe", "et.exe"):
                    plain_role = "看表格的窗口"
                    plain_note = f"打开着《{_clean_window_title(title)}》"
                elif proc in ("steam.exe", "steamwebhelper.exe") or "steam" in tl:
                    plain_role = "游戏库窗口"
                    plain_note = "里面可以选电脑里装的游戏"
                elif is_console:
                    plain_role = "黑色命令小窗口"
                    plain_note = "正在运行后台程序"
                else:
                    plain_role = f"《{_clean_window_title(title)}》窗口"
                    plain_note = ""

                wins.append(
                    {
                        "hwnd": hwnd,
                        "title": _clean_window_title(title),
                        "plain_role": plain_role,
                        "plain_note": plain_note,
                        "is_foreground": hwnd == fg_hwnd,
                        "is_shengban_runner": is_shengban_runner,
                        "is_explorer": is_explorer,
                        "is_browser": is_browser,
                    }
                )
            except Exception:
                pass
            return True

        try:
            user32.EnumWindows(_ENUM_WINDOWS_PROC(_cb), 0)
        except Exception as exc:
            logger.debug("全景窗口枚举警告: %s", exc)
        return wins

    def build_screen_panorama(
        self,
        web_ctrl: Any = None,
        target_hint: str = "",
        sweep_scroll: bool = True,
        on_step: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """全景智能看屏：0.2秒摸清屏幕上所有开着的窗口，用人话实时报出当前步骤，并把主窗口左边列表和中间内容看全。"""
        step_cb = on_step or (lambda _s: None)
        explorer_map = self._inspect_explorer_windows_fast()
        visible_wins = self._describe_visible_windows(explorer_map)

        # 区分真正的干活窗口与被动跑声伴的小黑窗
        work_wins = [w for w in visible_wins if not w["is_shengban_runner"]]
        runner_wins = [w for w in visible_wins if w["is_shengban_runner"]]
        hint = (target_hint or "").strip()

        # 若明确只要看电脑桌面的图标，或屏幕上没有任何打开的可见窗口 -> 读桌面图标并顺带交代小黑窗
        pure_desktop_icons = ("桌面图标" in hint or "桌面文件" in hint) or (not visible_wins)
        if pure_desktop_icons:
            step_cb("看到你现在对着电脑桌面，正在帮你看一眼桌面上放了哪些东西。")
            desk = self.inspect_desktop_surface()
            desk["visible_windows"] = [
                {"role": w["plain_role"], "note": w["plain_note"]} for w in visible_wins[:5]
            ]
            desk["needs_llm_summary"] = True
            desk["llm_context"] = {
                "scene": "电脑桌面",
                "visible_windows": desk["visible_windows"],
                "desktop_folders": (desk.get("folders") or [])[:10],
                "desktop_documents": (desk.get("documents") or [])[:10],
                "desktop_apps": (desk.get("apps") or [])[:12],
            }
            return desk

        # 选出最该重点细看的主窗口（优先前景工作窗；如果前景不小心落在声伴小黑窗上，自动选紧挨着它的工作窗细看！）
        primary: Optional[Dict[str, Any]] = None
        if any(k in hint for k in ("浏览器", "网页")):
            primary = next((w for w in work_wins if w["is_browser"]), None)
        elif any(k in hint for k in ("文件", "文件夹")):
            primary = next((w for w in work_wins if w["is_explorer"]), None)

        if primary is None:
            fg_work = next((w for w in work_wins if w["is_foreground"]), None)
            primary = fg_work or (work_wins[0] if work_wins else visible_wins[0])

        # 第一时间发出真实动态的“做到哪一步”大白话进展汇报（非预录罐头词！）
        role_names = list(dict.fromkeys(w["plain_role"] for w in visible_wins[:3]))
        if len(role_names) >= 2:
            step_cb(f"看到你屏幕上开着{'和'.join(role_names)}，正在帮你仔细看{primary['plain_role']}里面的内容。")
        else:
            step_cb(f"看到你正开着{primary['plain_role']}，正在帮你把里面的内容看全。")

        win_overview = [
            {
                "role": w["plain_role"],
                "note": w["plain_note"],
                "is_current_focus": w["hwnd"] == primary["hwnd"],
            }
            for w in visible_wins[:5]
        ]

        # 情况 A：主窗口是“看电脑文件的窗口”（0.3 秒直读左栏 + 当前文件夹与内容，告别 7 秒慢 OCR！）
        if primary["is_explorer"]:
            exp = explorer_map.get(primary["hwnd"]) or {}
            folder_name = exp.get("folder_name") or primary["title"]
            subfolders = exp.get("subfolders") or []
            files = exp.get("files") or []
            left_sidebar = self._read_explorer_left_sidebar(primary["hwnd"])

            # 组装兜底自然人话（即使离线没有大模型也能讲得清清楚楚、零专业术语）
            fb_parts: List[str] = []
            if len(visible_wins) >= 2 and runner_wins:
                fb_parts.append("你现在屏幕上开着两个窗口：一个是运行声伴的黑色小窗口，平时不用管它；另一个是看电脑文件的窗口。")
            elif len(visible_wins) >= 2:
                fb_parts.append(f"你现在屏幕上开着{'、'.join(role_names)}这几个窗口，最主要的是看电脑文件的窗口。")
            else:
                fb_parts.append("你现在屏幕上开着看电脑文件的窗口。")

            if left_sidebar:
                fb_parts.append(f"看文件窗口的左边那一排是常用去处，有{'、'.join(left_sidebar[:7])}这些。")
            fb_parts.append(f"中间主界面现在打开的是“{folder_name}”这个文件夹，")
            item_bits = []
            if subfolders:
                item_bits.append(f"里面有 {exp.get('total_subfolders', len(subfolders))} 个子文件夹，比如{'、'.join(subfolders[:5])}")
            if files:
                item_bits.append(f"还有 {exp.get('total_files', len(files))} 份文件，像{'、'.join(files[:5])}")
            if item_bits:
                fb_parts.append("，".join(item_bits) + "。")
            else:
                fb_parts.append("里面暂时是空的。")
            fb_parts.append("你是想打开里面哪一个，还是切到左边别的地方看看？")

            # 缓存剩余条目支持“接着念”
            rem: List[str] = []
            if len(subfolders) > 5:
                rem.append("剩下的子文件夹还有：" + "、".join(subfolders[5:]))
            if len(files) > 5:
                rem.append("剩下的文件还有：" + "、".join(files[5:]))
            self._remaining_blocks = rem
            self._last_app_title = folder_name
            self._last_read_ts = time.time()

            return {
                "ok": True,
                "surface": "explorer_panorama",
                "title": folder_name,
                "visible_windows": win_overview,
                "left_sidebar": left_sidebar,
                "current_folder": folder_name,
                "subfolders": subfolders,
                "files": files,
                "needs_llm_summary": True,
                "llm_context": {
                    "scene": "屏幕全景与看文件窗口",
                    "all_visible_windows": win_overview,
                    "explorer_left_sidebar": left_sidebar[:12],
                    "explorer_open_folder": folder_name,
                    "folder_subfolders": subfolders[:8],
                    "folder_files": files[:8],
                    "has_more_items": bool(rem),
                },
                "summary": "".join(fb_parts),
            }

        # 情况 B：主窗口是浏览器且扩展在线
        if primary["is_browser"] and web_ctrl is not None and getattr(web_ctrl, "extension_connected", False):
            scan = web_ctrl.scan_and_denoise_page(sweep_scroll=sweep_scroll)
            if scan.get("ok"):
                ctx = dict(scan.get("llm_context") or {})
                ctx["all_visible_windows"] = win_overview
                scan["visible_windows"] = win_overview
                scan["llm_context"] = ctx
                scan["needs_llm_summary"] = True
                return scan

        # 情况 C：如果用户明确问“桌面上有什么”且当前除了小黑窗外没有别的工作窗 -> 读桌面图标
        if "桌面" in hint and not work_wins:
            desk = self.inspect_desktop_surface()
            desk["visible_windows"] = win_overview
            desk["needs_llm_summary"] = True
            desk["llm_context"] = {
                "scene": "电脑桌面与运行中的声伴小黑窗",
                "all_visible_windows": win_overview,
                "desktop_folders": (desk.get("folders") or [])[:10],
                "desktop_documents": (desk.get("documents") or [])[:10],
                "desktop_apps": (desk.get("apps") or [])[:12],
            }
            return desk

        # 情况 D：其他桌面软件窗口（微信/音乐/文档/设置/IDE 等）-> UIA 优先 + 按需 OCR 补位
        insp = self.inspect_window_elements(
            app_query="",
            force_ocr=False,
            sweep_scroll=False,  # 首屏极速 1~3 秒先拿完整结构，防止 14 秒死等
            target_hwnd=primary["hwnd"],
        )
        if insp.get("ok"):
            ctx = dict(insp.get("llm_context") or {})
            ctx["all_visible_windows"] = win_overview
            ctx["primary_role"] = primary["plain_role"]
            insp["visible_windows"] = win_overview
            insp["llm_context"] = ctx
            insp["needs_llm_summary"] = True
            return insp

        desk = self.inspect_desktop_surface()
        desk["visible_windows"] = win_overview
        return desk

    def inspect_desktop_surface(self) -> Dict[str, Any]:
        """当用户眼前正对着 Windows 桌面（或明确询问“桌面上有什么”）时，完整分类读出桌面文件夹、文档与软件图标。"""
        desktop_dirs: List[Path] = []
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as k:
                raw_val, _ = winreg.QueryValueEx(k, "Desktop")
                p_reg = Path(os.path.expandvars(str(raw_val)))
                if p_reg.exists():
                    desktop_dirs.append(p_reg)
        except Exception:
            pass
        for cand in (Path.home() / "Desktop", Path(r"C:\Users\Public\Desktop")):
            if cand.exists() and all(str(cand.resolve()).lower() != str(d.resolve()).lower() for d in desktop_dirs):
                desktop_dirs.append(cand)

        folders: List[str] = []
        docs: List[str] = []
        apps: List[str] = []
        seen = set()
        for d in desktop_dirs:
            try:
                for item in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                    name = strip_emoji(item.name).strip()
                    if not name or name.startswith((".", "~$")) or name.lower() == "desktop.ini":
                        continue
                    key = item.stem.lower() if item.suffix.lower() in (".lnk", ".url") else name.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    if item.is_dir():
                        folders.append(name)
                    elif item.suffix.lower() in (".lnk", ".url", ".exe"):
                        apps.append(strip_emoji(item.stem).strip())
                    else:
                        docs.append(name)
            except Exception:
                continue

        open_wins = [w["title"] for w in self.list_windows() if not w.get("minimized")][:4]
        parts: List[str] = []
        total_icons = len(folders) + len(docs) + len(apps)
        if total_icons == 0:
            parts.append("你现在电脑桌面上干干净净的，没放多余的图标和文件。")
        else:
            parts.append(f"帮你把电脑桌面从头到尾看了一遍，桌面上现在一共有 {total_icons} 样东西。")
            if folders:
                parts.append(f"文件夹有 {len(folders)} 个，分别是：{'、'.join(folders[:6])}" + (" 等。" if len(folders) > 6 else "。"))
            if docs:
                parts.append(f"直接放着的文件有 {len(docs)} 份，比如：{'、'.join(docs[:6])}" + (" 等。" if len(docs) > 6 else "。"))
            if apps:
                parts.append(f"软件图标有 {len(apps)} 个，像 {'、'.join(apps[:8])}" + (" 这些。" if len(apps) > 8 else "。"))

        extra_blocks: List[str] = []
        if len(folders) > 6:
            extra_blocks.append("剩下的文件夹还有：" + "、".join(folders[6:]))
        if len(docs) > 6:
            extra_blocks.append("剩下的文件还有：" + "、".join(docs[6:]))
        if len(apps) > 8:
            extra_blocks.append("剩下的软件图标还有：" + "、".join(apps[8:]))
        self._remaining_blocks = extra_blocks
        self._last_app_title = "电脑桌面"
        self._last_read_ts = time.time()

        if open_wins:
            parts.append(f"另外电脑上还开着 {'、'.join(open_wins)} 这几个窗口。")
        if extra_blocks:
            parts.append("想听剩下全部图标，或者想打开哪一个，直接告诉我名字就行。")
        else:
            parts.append("你想打开哪一个，或者想让我帮你念哪份文件？")

        return {
            "ok": True,
            "surface": "windows_desktop",
            "title": "电脑桌面",
            "folders": folders,
            "documents": docs,
            "apps": apps,
            "open_windows": open_wins,
            "verified_evidence": {"surface": "windows_desktop", "icon_count": total_icons},
            "summary": "".join(parts),
        }

    def continue_reading(self) -> Dict[str, Any]:
        """续读刚才窗口或桌面剩余未念完的内容。"""
        if not self._remaining_blocks:
            return {"ok": True, "summary": "刚才那一页的内容已经全部念完啦。"}
        chunk: List[str] = []
        used = 0
        while self._remaining_blocks:
            nxt = self._remaining_blocks[0]
            if chunk and used + len(nxt) > 340:
                break
            chunk.append(self._remaining_blocks.pop(0))
            used += len(nxt)
        self._last_read_ts = time.time()
        tail = f" 后面还剩 {len(self._remaining_blocks)} 段，想继续听再叫我。" if self._remaining_blocks else " 到这里就全部念完啦。"
        return {
            "ok": True,
            "remaining_count": len(self._remaining_blocks),
            "summary": "接着刚才往下念：" + "；".join(chunk) + "。" + tail,
        }

    def scroll_window(
        self,
        direction: str = "down",
        region: str = "main",
        amount: int = 1,
    ) -> Dict[str, Any]:
        """在活动窗口指定区域（left/main/center）按方向滚动（支持 bottom 直到底部 / top 直到顶部），并返回新露出内容。"""
        hwnd = self._last_hwnd or win32gui.GetForegroundWindow()
        if not hwnd or not win32gui.IsWindow(hwnd) or "声伴" in self._safe_window_title(hwnd):
            wins = self.list_windows()
            hwnd = wins[0]["hwnd"] if wins else hwnd
        if not hwnd or not win32gui.IsWindow(hwnd):
            return {"ok": False, "error": "当前没有可滚动的活动窗口。"}

        self._force_foreground(hwnd)
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        title = _clean_window_title(self._safe_window_title(hwnd))
        x_map = {"left": 0.12, "sidebar": 0.12, "main": 0.48, "right": 0.68, "center": 0.50}
        x_frac = x_map.get((region or "main").lower(), 0.48)
        d = (direction or "down").strip().lower()
        before_thumb = self._window_thumb(hwnd, l, t, r, b)

        if d in ("bottom", "end", "top", "home"):
            dy_unit = -720 if d in ("bottom", "end") else 720
            still_count = 0
            for _ in range(18):
                if self._is_cancelled():
                    return self._cancelled_result()
                prev_t = self._window_thumb(hwnd, l, t, r, b)
                self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=dy_unit, x_frac=x_frac)
                time.sleep(0.15)
                cur_t = self._window_thumb(hwnd, l, t, r, b)
                if prev_t is not None and not self._thumbs_moved(prev_t, cur_t):
                    still_count += 1
                    if still_count >= 2:
                        break
                else:
                    still_count = 0
        else:
            steps = max(1, min(30, int(amount or 1)))
            for _ in range(steps):
                if self._is_cancelled():
                    return self._cancelled_result()
                if d == "down":
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-480, x_frac=x_frac)
                elif d == "up":
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=480, x_frac=x_frac)
                elif d == "right":
                    self._scroll_window_view(hwnd, l, t, r, b, dx=480, dy=0, x_frac=x_frac)
                elif d == "left":
                    self._scroll_window_view(hwnd, l, t, r, b, dx=-480, dy=0, x_frac=x_frac)
                time.sleep(0.14)

        after_thumb = self._window_thumb(hwnd, l, t, r, b)
        moved = self._thumbs_moved(before_thumb, after_thumb)
        self._last_hwnd = hwnd
        self._last_app_title = title

        # 顺手做一次轻量单屏扫描，把刚露出来的选项直接带给大模型方便立刻点击
        snap = self.inspect_window_elements(app_query="", force_ocr=False, sweep_scroll=False)
        dir_cn = {"bottom": "最底", "end": "最底", "top": "最顶", "home": "最顶", "down": "下", "up": "上", "left": "左", "right": "右"}.get(d, d)
        return {
            "ok": True,
            "moved": moved,
            "direction": d,
            "region": region,
            "title": title,
            "layout": snap.get("layout", {}),
            "content_blocks": snap.get("content_blocks", [])[:12],
            "elements": snap.get("elements", [])[:20],
            "summary": (
                f"已经在《{title}》里翻到{dir_cn}了，下面是新露出来的内容。"
                if moved
                else f"在《{title}》里往{dir_cn}拉了拉，已经到头啦。"
            ),
        }

    def _live_find_target_in_window(
        self,
        hwnd: int,
        text_query: str,
        region: str = "any",
        max_y_delta_from: Optional[Tuple[int, int]] = None,
    ) -> Optional[DesktopElement]:
        """当缓存列表未命中目标时，当场执行【带空间围栏的深层 UIA 搜索 -> 极速视觉 OCR（含长框切片）搜索】精准抓出真实坐标！"""
        if not hwnd or not win32gui.IsWindow(hwnd) or not text_query.strip():
            return None
        sw = max(1, user32.GetSystemMetrics(0))
        sensitive_kws = self.cfg.sensitive_keywords
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        raw_t = (self._safe_window_title(hwnd) or "").lower()
        is_browser = any(k in raw_t for k in ("chrome", "edge", "firefox"))
        best_elem: Optional[DesktopElement] = None
        best_score = 0.0

        # Layer 2: 带独立 STA COM 硬限时的深度定向 UIA 搜索（严格遵守 region 围栏）
        def _search_uia() -> Tuple[Optional[DesktopElement], float]:
            from pywinauto import Application
            local_best: Optional[DesktopElement] = None
            local_sc = 0.0
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.8)
            dlg = app.window(handle=hwnd)
            deadline = time.monotonic() + 2.4
            for idx_n, ctrl in enumerate(dlg.descendants()):
                if idx_n > 1200 or time.monotonic() > deadline:
                    break
                try:
                    raw = strip_emoji(
                        (ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip()
                    )
                    if not raw or len(raw) > 90:
                        continue
                    sc = _fuzzy_score(text_query, raw)
                    if sc <= local_sc or sc < 0.62:
                        continue
                    rect = ctrl.rectangle()
                    if rect.width() < 6 or rect.height() < 6:
                        continue
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
                    if not self._in_region(cx, cy, l, t, r, b, region=region, is_browser=is_browser):
                        continue
                    if max_y_delta_from is not None:
                        ref_y, lim = max_y_delta_from
                        if abs(cy - ref_y) > lim:
                            continue
                    local_sc = sc
                    local_best = DesktopElement(
                        index=len(self._last_elements) + 1,
                        name=raw,
                        control_type=ctrl.element_info.control_type or "UIA",
                        source="uia_live",
                        center_x=cx,
                        center_y=cy,
                        x_ratio=round(cx / float(sw), 3),
                        sensitive=any(sk in raw for sk in sensitive_kws),
                    )
                    if local_sc >= 0.96:
                        return local_best, local_sc
                except Exception:
                    continue
            return local_best, local_sc

        uia_hit = self._run_uia_with_timeout(_search_uia, timeout_sec=3.2)
        if uia_hit and uia_hit[0] is not None:
            best_elem, best_score = uia_hit
            if best_score >= 0.80:
                return best_elem

        # Layer 3: 实时视觉 OCR 定位（专攻图文磁贴/电台卡片/自绘按钮，含横排粘连框字符级精确切片 + 同行拼接！）
        try:
            crop_box = (max(0, l), max(0, t), max(l + 50, r), max(t + 50, b))
            rows = self._ocr_region_boxes(hwnd, crop_box, scale=1.5)

            for txt, cx, cy, sx0, _sy0, sx1, _sy1 in rows:
                sc = _fuzzy_score(text_query, txt)
                if sc > best_score and sc >= 0.62:
                    sub_cx = self._refine_ocr_subbox_x(text_query, txt, sx0, sx1) if len(txt) >= len(text_query) + 2 else cx
                    if not self._in_region(sub_cx, cy, l, t, r, b, region=region, is_browser=is_browser):
                        continue
                    if max_y_delta_from is not None and abs(cy - max_y_delta_from[0]) > max_y_delta_from[1]:
                        continue
                    best_score = sc
                    best_elem = DesktopElement(
                        index=len(self._last_elements) + 1,
                        name=txt,
                        control_type="OCRTarget",
                        source="ocr_live",
                        center_x=sub_cx,
                        center_y=cy,
                        x_ratio=round(sub_cx / float(sw), 3),
                        sensitive=any(sk in txt for sk in sensitive_kws),
                    )

            # 同行相邻框拼接匹配（防止 "systemo" + "的电台" 被 OCR 拆成两块）
            if best_score < 0.85 and len(rows) >= 2:
                for i in range(len(rows) - 1):
                    t1, cx1, cy1, x1_l, y1, _x1_r, _y1_b = rows[i]
                    t2, cx2, cy2, _x2_l, y2, x2_r, _y2_b = rows[i + 1]
                    if abs(y1 - y2) <= 22 and abs(cx2 - cx1) <= 260:
                        merged = f"{t1}{t2}"
                        sc = _fuzzy_score(text_query, merged)
                        if sc > best_score and sc >= 0.64:
                            mcx = (cx1 + cx2) // 2
                            mcy = (cy1 + cy2) // 2
                            if not self._in_region(mcx, mcy, l, t, r, b, region=region, is_browser=is_browser):
                                continue
                            if max_y_delta_from is not None and abs(mcy - max_y_delta_from[0]) > max_y_delta_from[1]:
                                continue
                            best_score = sc
                            best_elem = DesktopElement(
                                index=len(self._last_elements) + 1,
                                name=merged,
                                control_type="OCRTarget",
                                source="ocr_live",
                                center_x=mcx,
                                center_y=mcy,
                                x_ratio=round(mcx / float(sw), 3),
                                sensitive=any(sk in merged for sk in sensitive_kws),
                            )
        except Exception as exc:
            logger.debug("实时定向 OCR 搜索跳过: %s", exc)

        return best_elem

    def click_element(
        self,
        index: Optional[int] = None,
        text_query: str = "",
        action: str = "click",
        scroll_if_missing: bool = True,
        region: str = "main",
    ) -> Dict[str, Any]:
        """四层自愈精准点击（空间围栏缓存 -> 深层实时 UIA -> 切片 OCR -> 自动滚屏补搜 -> 点后 0.3s 实证状态核验）。"""
        hwnd = self._last_hwnd
        if not hwnd or not win32gui.IsWindow(hwnd):
            fg = win32gui.GetForegroundWindow()
            if fg and "声伴" not in self._safe_window_title(fg):
                hwnd = fg
                self._last_hwnd = fg
                self._last_app_title = _clean_window_title(self._safe_window_title(fg))

        wl, wt, wr, wb = win32gui.GetWindowRect(hwnd) if (hwnd and win32gui.IsWindow(hwnd)) else (0, 0, 1920, 1080)
        raw_wt = (self._safe_window_title(hwnd) or "").lower() if hwnd else ""
        is_browser = any(k in raw_wt for k in ("chrome", "edge", "firefox"))

        target: Optional[DesktopElement] = None
        if index is not None:
            for e in self._last_elements:
                if e.index == index:
                    target = e
                    break
        if target is None and text_query:
            best_sc = 0.0
            for e in self._last_elements:
                if hwnd and not self._in_region(e.center_x, e.center_y, wl, wt, wr, wb, region=region, is_browser=is_browser):
                    continue
                sc = _fuzzy_score(text_query, e.name)
                if sc > best_sc and sc >= 0.64:
                    best_sc = sc
                    target = e

        # Layer 2 & 3：缓存没命中 -> 当场在指定区域里深层 UIA + 切片 OCR 实时搜坐标！
        if target is None and text_query and hwnd:
            self._emit_progress(f"正在窗口画面里精准定位“{text_query}”")
            self._force_foreground(hwnd)
            time.sleep(0.12)
            target = self._live_find_target_in_window(hwnd, text_query, region=region)
            # 若明确在某具体区域仍没搜到、且用户传的是 left/main 等窄区，不贸然跨区乱点顶栏 Tab

        # Layer 3.5（自愈滚动补搜）：当前屏仍未找到且允许滚动 -> 在指定区域向下滚最多 2 屏继续找并停在原地！
        if target is None and text_query and hwnd and scroll_if_missing:
            x_frac = 0.14 if region in ("left", "sidebar") else 0.60
            prev_t = self._window_thumb(hwnd, wl, wt, wr, wb)
            for _ in range(2):
                self._scroll_window_view(hwnd, wl, wt, wr, wb, dx=0, dy=-480, x_frac=x_frac)
                time.sleep(0.28)
                cur_t = self._window_thumb(hwnd, wl, wt, wr, wb)
                if prev_t is not None and not self._thumbs_moved(prev_t, cur_t):
                    break
                prev_t = cur_t
                target = self._live_find_target_in_window(hwnd, text_query, region=region)
                if target is not None:
                    break

        if not target:
            return {
                "ok": False,
                "error": f"在当前区域和往下翻了两屏都没准确看到“{text_query or index}”，我绝不盲点别的按钮，可以换个侧边栏入口或站内搜索再找。",
            }

        if target.sensitive or any(sk in target.name for sk in self.cfg.sensitive_keywords):
            approved = self.confirm.request_confirmation(
                action_type="desktop_sensitive_click",
                summary=f"即将在《{self._last_app_title}》中点击敏感按钮“{target.name}”",
                details={"window": self._last_app_title, "target": target.name},
                pan=(target.x_ratio - 0.5) * 1.2,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": f"已取消点击“{target.name}”。"}

        before_thumb = None
        before_title = ""
        if hwnd and win32gui.IsWindow(hwnd):
            self._force_foreground(hwnd)
            time.sleep(0.12)
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            before_thumb = self._window_thumb(hwnd, l, t, r, b)
            before_title = self._safe_window_title(hwnd)

        act = (action or "click").strip().lower()
        is_media_app = any(h in (self._last_app_title or "").lower() for h in _MEDIA_APP_HINTS)
        in_sidebar = False
        if hwnd and win32gui.IsWindow(hwnd):
            wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
            in_sidebar = ((target.center_x - wl) / float(max(1, wr - wl))) < 0.28
        is_nav_entry = in_sidebar or target.name.strip() in ("播放列表", "歌单", "资料库", "主页", "广播", "浏览", "Playlists", "Library")

        if act == "double_click":
            pyautogui.doubleClick(target.center_x, target.center_y)
            time.sleep(0.32)
            note = "并双击打开"
        elif act == "right_click":
            pyautogui.rightClick(target.center_x, target.center_y)
            time.sleep(0.25)
            note = "并弹出右键菜单"
        elif (act == "play" and not is_nav_entry) or (
            is_media_app and not is_nav_entry and any(k in target.name.lower() for k in ("电台", "station", "精选", "mix"))
        ):
            # 歌曲行 (ListItem / Track)：优先直接双击行启播（严禁再去误点歌单顶部全局 Play！）
            if target.control_type in ("ListItem", "DataItem") or "track" in target.name.lower():
                pyautogui.doubleClick(target.center_x, target.center_y)
                time.sleep(0.40)
                note = "并已双击尝试启播"
            else:
                pyautogui.moveTo(target.center_x, target.center_y, duration=0.12)
                time.sleep(0.35)
                pyautogui.click(target.center_x, target.center_y)
                time.sleep(0.42)
                # 只在目标卡片自身附近 (|dy| <= 75, |dx| <= 260) 找悬停出现的播放按钮，彻底杜绝误点顶栏 Play！
                play_btn = (
                    self._live_find_target_in_window(
                        hwnd, "播放", region="main", max_y_delta_from=(target.center_y, 75)
                    )
                    if hwnd
                    else None
                )
                if play_btn and ("列表" in play_btn.name or "历史" in play_btn.name or abs(play_btn.center_x - target.center_x) > 260):
                    play_btn = None
                if play_btn is None and hwnd:
                    play_btn = self._live_find_target_in_window(
                        hwnd, "Play", region="main", max_y_delta_from=(target.center_y, 75)
                    )
                    if play_btn and ("playlist" in play_btn.name.lower() or abs(play_btn.center_x - target.center_x) > 260):
                        play_btn = None
                if play_btn:
                    pyautogui.click(play_btn.center_x, play_btn.center_y)
                    time.sleep(0.35)
                    note = "并已点击卡片播放按钮"
                else:
                    pyautogui.doubleClick(target.center_x, target.center_y)
                    time.sleep(0.35)
                    note = "并已双击尝试启播"
        else:
            # 普通按钮或侧边栏导航入口：干净单击；若处于无前台焦点状态同时补发 WM_LBUTTONDOWN/UP 到子窗口确保点中
            if hwnd and win32gui.GetForegroundWindow() == hwnd:
                pyautogui.click(target.center_x, target.center_y)
            else:
                pyautogui.click(target.center_x, target.center_y)
                if hwnd and win32gui.IsWindow(hwnd):
                    try:
                        # 兼容非前台时向子渲染窗口直发点击消息
                        cl, ct, _, _ = win32gui.GetWindowRect(hwnd)
                        rel_x = max(1, target.center_x - cl)
                        rel_y = max(1, target.center_y - ct)
                        lp = ((rel_y & 0xFFFF) << 16) | (rel_x & 0xFFFF)
                        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp)
                        time.sleep(0.03)
                        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lp)
                    except Exception:
                        pass
            time.sleep(0.32)
            note = ""

        # 点后轻量状态变化核验 + 若是播放动作则顺带读 SMTC 真实曲目（替大模型省掉一整轮调用！）
        screen_changed = False
        after_title = before_title
        after_preview: List[str] = []
        if hwnd and win32gui.IsWindow(hwnd):
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            after_thumb = self._window_thumb(hwnd, l, t, r, b)
            after_title = self._safe_window_title(hwnd)
            screen_changed = (after_title != before_title) or self._thumbs_moved(before_thumb, after_thumb)
            if screen_changed:
                snap = self.inspect_window_elements(app_query="", force_ocr=False, sweep_scroll=False)
                after_preview = (snap.get("content_blocks") or [])[:10]
                if not after_preview:
                    after_preview = [e["name"] for e in (snap.get("elements") or [])[:10]]

        now_playing = None
        sysmedia = getattr(self, "sysmedia", None)
        if sysmedia is not None and (act == "play" or (is_media_app and act == "double_click")):
            try:
                smtc = sysmedia.media_control("status")
                if smtc.get("ok"):
                    now_playing = {
                        "playing": smtc.get("playing"),
                        "title": smtc.get("title"),
                        "artist": smtc.get("artist"),
                    }
            except Exception:
                pass

        return {
            "ok": True,
            "clicked": asdict(target),
            "x_ratio": target.x_ratio,
            "screen_changed": screen_changed,
            "window_title": _clean_window_title(after_title),
            "after_content_preview": after_preview,
            "now_playing": now_playing,
            "summary": f"已经在《{self._last_app_title}》里点中了“{target.name}”{note}。"
            + (
                f"当前系统正播放：《{now_playing.get('title')}》（{now_playing.get('artist')}）。"
                if now_playing and now_playing.get("playing")
                else ""
            ),
        }

    def type_text(self, text: str, press_enter: bool = False, clear_first: bool = True) -> Dict[str, Any]:
        """通过 Windows 剪贴板粘贴稳定输入任意中英文内容（默认先全选清空旧搜索词防拼接）。"""
        val = str(text or "")
        if not val:
            return {"ok": False, "error": "输入内容为空。"}
        if self._last_hwnd and win32gui.IsWindow(self._last_hwnd):
            self._force_foreground(self._last_hwnd)
            time.sleep(0.10)

        old_clip = None
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                    old_clip = win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
            except Exception:
                old_clip = None
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, val)
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

        if clear_first:
            pyautogui.hotkey("ctrl", "a")
            time.sleep(0.05)
            pyautogui.press("backspace")
            time.sleep(0.05)

        pyautogui.hotkey("ctrl", "v")
        time.sleep(0.15)
        if press_enter:
            pyautogui.press("enter")
            time.sleep(0.25)

        if old_clip is not None:
            try:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32clipboard.CF_UNICODETEXT, old_clip)
            except Exception:
                pass
            finally:
                try:
                    win32clipboard.CloseClipboard()
                except Exception:
                    pass

        return {
            "ok": True,
            "summary": f"已经输入“{val[:30]}”" + ("并按下了回车。" if press_enter else "。"),
        }

    def send_chat_message(self, recipient: str, message_text: str) -> Dict[str, Any]:
        """社交软件（微信/QQ）安全回复闭环：发前强制朗读收件人与完整正文并触发双震硬拦截确认，杜绝发错人！"""
        rec = strip_emoji(recipient or "").strip() or "当前聊天对象"
        msg = strip_emoji(message_text or "").strip()
        if not msg:
            return {"ok": False, "error": "还没告诉我您要发什么内容呢。"}

        approved = self.confirm.request_confirmation(
            action_type="chat_send_message",
            summary=f"即将给“{rec}”发送消息：{msg}",
            details={"recipient": rec, "message": msg},
            pan=0.0,
        )
        if not approved:
            return {"ok": False, "cancelled": True, "error": f"已取消给“{rec}”发消息。"}

        hwnd = self._last_hwnd
        if not hwnd or not win32gui.IsWindow(hwnd):
            win = self._find_window("微信") or self._find_window("QQ")
            hwnd = win["hwnd"] if win else None
        if not hwnd or not win32gui.IsWindow(hwnd):
            return {"ok": False, "error": "请先打开微信或聊天窗口再让我发消息。"}

        self._force_foreground(hwnd)
        time.sleep(0.15)
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        # 微信/QQ 聊天输入框稳定位于窗口右下角（x≈62%, y≈86%）
        inp_x = int(l + (r - l) * 0.62)
        inp_y = int(t + (b - t) * 0.86)
        pyautogui.click(inp_x, inp_y)
        time.sleep(0.15)
        res = self.type_text(msg, press_enter=True, clear_first=False)
        if not res.get("ok"):
            return res
        return {
            "ok": True,
            "summary": f"已经把消息发给“{rec}”啦，内容是：{msg}。",
        }

    def press_keys(self, keys: str) -> Dict[str, Any]:
        """向当前活动窗口发送快捷键或按键（如 enter、space、ctrl+f、pagedown、up、down）。"""
        raw = (keys or "").strip().lower()
        if not raw:
            return {"ok": False, "error": "未指定按键名称。"}
        if self._last_hwnd and win32gui.IsWindow(self._last_hwnd):
            self._force_foreground(self._last_hwnd)
            time.sleep(0.08)
        parts = [p.strip() for p in raw.split("+") if p.strip()]
        if len(parts) == 1:
            pyautogui.press(parts[0])
        else:
            pyautogui.hotkey(*parts)
        time.sleep(0.18)
        return {"ok": True, "summary": f"已按下按键 {raw}。"}

    def find_wechat_or_recent_file(self, keyword: str, copy_to_desktop: bool = False) -> Dict[str, Any]:
        """场景二（微信找文件闭环）：检索微信本地附件目录、下载目录与演示目录，读取列结构并报路径。"""
        self._emit_progress(f"正在检索微信与本地最近文件中的“{keyword}”")
        home = Path.home()
        search_dirs: List[Path] = []

        # 微信默认文件目录：Documents\WeChat Files\*\FileStorage\File\
        wx_root = home / "Documents" / "WeChat Files"
        if wx_root.exists():
            for p in wx_root.glob("*/FileStorage/File"):
                search_dirs.append(p)
        wx_new = home / "Documents" / "xwechat_files"
        if wx_new.exists():
            for p in wx_new.glob("*/msg/file"):
                search_dirs.append(p)

        search_dirs.extend([
            resolve_path(self.cfg.get("desktop.demo_workspace", "demo_files")),
            home / "Desktop",
            home / "Downloads",
            home / "Documents",
        ])

        matched_files: List[Tuple[float, Path]] = []
        kw_clean = keyword.strip().strip("《》")
        for d in search_dirs:
            if not d.exists():
                continue
            try:
                for p in d.rglob("*"):
                    if not p.is_file() or p.name.startswith("~$"):
                        continue
                    if kw_clean.lower() in p.name.lower():
                        matched_files.append((p.stat().st_mtime, p))
            except Exception:
                continue

        if not matched_files:
            return {"ok": False, "error": f"未在微信文件目录或本地常用文件夹中找到包含“{keyword}”的附件。"}

        # 取最新修改的一个
        matched_files.sort(key=lambda item: item[0], reverse=True)
        found_path = matched_files[0][1].resolve()
        final_path = found_path

        if copy_to_desktop:
            desktop_dst = home / "Desktop" / found_path.name
            if found_path != desktop_dst:
                self.snapshots.snapshot_file(desktop_dst, f"保存附件《{found_path.name}》至桌面")
                shutil.copy2(found_path, desktop_dst)
                final_path = desktop_dst

        extra_info = ""
        if final_path.suffix.lower() in (".xlsx", ".xlsm"):
            info = self.office.inspect_excel(str(final_path))
            if info.get("ok"):
                cols = "、".join(info["columns"])
                extra_info = f"，包含{cols}共 {info['column_count']} 列（{info['data_row_count']} 行）"

        loc_hint = "桌面" if final_path.parent == (home / "Desktop") else str(final_path.parent.name)
        return {
            "ok": True,
            "path": str(final_path),
            "filename": final_path.name,
            "summary": f"已找到《{final_path.name}》位于{loc_hint}{extra_info}，需要现在打开查看吗？",
        }

    # ------------------------------------------------------------------
    # 三大高可靠性目标级自核验闭环技能（微信列表+气泡辨认 / Apple Music 首尾点播 / Steam 库）
    # ------------------------------------------------------------------
    @staticmethod
    def _is_wechat_meta_token(txt: str) -> bool:
        s = (txt or "").strip()
        if not s or len(s) <= 1:
            return True
        if s in ("搜索", "Q搜索", "Q搜素", "搜素", "聊天", "通讯录", "收藏", "朋友圈", "视频号", "看一看", "搜一搜"):
            return True
        if re.match(r"^(?:\d{1,2}:\d{2}|昨天|前天|星期[一二三四五六日天]|周[一二三四五六日天]|\d{1,2}[月/.-]\d{1,2}日?(?:\s*\d{1,2}:\d{2})?)$", s):
            return True
        if re.match(r"^\[?(?:\d+\s*条|语音|图片|视频|文件|动画表情|小程序|链接|音乐|位置|名片|转账|红包)\]?$", s):
            return True
        return False

    def _detect_wechat_split_x(self, hwnd: int, l: int, t: int, r: int, b: int) -> int:
        """动态识别微信 4.0/经典版左栏列表与右栏聊天区的真实竖直分界线 X（适配任意窗口宽度与缩放）。"""
        win_w = max(1, r - l)
        # 在顶部区域 [l, r] 搜索“搜索”框与会话时间戳的位置
        top_box = (max(0, l + 40), max(0, t + 12), max(l + 180, min(r - 40, l + int(win_w * 0.45))), max(t + 120, min(b - 40, t + 360)))
        top_rows = self._ocr_region_boxes(hwnd, top_box, scale=1.5)
        ts_right_edges: List[int] = []
        search_right = 0
        for txt, _cx, _cy, sx0, _sy0, sx1, _sy1 in top_rows:
            clean = txt.strip()
            if clean in ("搜索", "Q搜索", "Q搜素", "搜素"):
                search_right = max(search_right, sx1)
            elif re.match(r"^(?:\d{1,2}:\d{2}|昨天|前天|星期[一二三四五六日天]|\d{1,2}/\d{1,2})$", clean):
                if (sx1 - l) < min(480, int(win_w * 0.36)):
                    ts_right_edges.append(sx1)
        if ts_right_edges:
            # 微信会话时间戳紧贴左栏右边界，向右留 14px 即为右栏起点
            est = max(ts_right_edges) + 14
            return max(l + 240, min(l + int(win_w * 0.38), est))
        if search_right > 0:
            est = search_right + 175
            return max(l + 260, min(l + int(win_w * 0.38), est))
        # 默认 Weixin.exe 左侧含图标栏约 310~330px（宽屏约 15.5%，窄屏约 28%）
        return l + max(295, min(360, int(win_w * 0.26)))

    @staticmethod
    def _classify_wechat_bubble_speaker(
        img: Optional[Image.Image],
        msg_box: Tuple[int, int, int, int],
        sx0: int,
        sy0: int,
        sx1: int,
        sy1: int,
        txt: str,
        partner_name: str,
    ) -> str:
        """结合微信气泡底色像素（#95EC69/#2B7A4B 绿底 vs 白/灰底）与左右边距像素位置，准确判定说话人。"""
        clean = (txt or "").strip()
        box_w = max(1, msg_box[2] - msg_box[0])
        rel_left = (sx0 - msg_box[0]) / float(box_w)
        rel_right = (sx1 - msg_box[0]) / float(box_w)
        rel_cx = (rel_left + rel_right) * 0.5
        width_ratio = (sx1 - sx0) / float(box_w)

        # 居中时间戳或系统撤回/提示语
        if (
            0.30 <= rel_cx <= 0.70
            and width_ratio < 0.28
            and re.match(
                r"^(?:\d{1,2}月\d{1,2}日\s*\d{1,2}:\d{2}|\d{4}年.*|\d{1,2}:\d{2}|昨天.*|星期.*\d{1,2}:\d{2}|.+撤回了一条消息)$",
                clean,
            )
        ):
            return "时间"

        # 对气泡区域做背景像素底色采样（在文本块内部及上下 6px 框里过滤出浅亮背景或绿色背景像素）
        green_hits = 0
        neutral_hits = 0
        if img is not None:
            try:
                import numpy as np
                ix0 = max(0, sx0 - msg_box[0] - 8)
                iy0 = max(0, sy0 - msg_box[1] - 6)
                ix1 = min(img.width, sx1 - msg_box[0] + 8)
                iy1 = min(img.height, sy1 - msg_box[1] + 6)
                if ix1 - ix0 >= 4 and iy1 - iy0 >= 4:
                    patch = np.asarray(img.crop((ix0, iy0, ix1, iy1)).convert("RGB"), dtype=np.int16)
                    r_ch, g_ch, b_ch = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
                    # 浅色主题微信我方气泡 (#95EC69 等)：G 明显高于 R 与 B
                    is_green_light = (g_ch >= 165) & ((g_ch - r_ch) >= 20) & ((g_ch - b_ch) >= 20)
                    # 深色主题微信我方气泡 (#2B7A4B / #3EB575 等)
                    is_green_dark = (g_ch >= 80) & ((g_ch - r_ch) >= 16) & ((g_ch - b_ch) >= 14)
                    green_hits = int(np.sum(is_green_light | is_green_dark))
                    # 非绿中性白/灰背景像素（排除纯黑字）
                    max_c = np.maximum(np.maximum(r_ch, g_ch), b_ch)
                    min_c = np.minimum(np.minimum(r_ch, g_ch), b_ch)
                    is_neutral = (max_c >= 140) & ((max_c - min_c) <= 18)
                    neutral_hits = int(np.sum(is_neutral))
            except Exception:
                pass

        if green_hits >= max(18, neutral_hits * 0.45):
            return "你"
        if rel_left <= 0.24:
            return partner_name or "对方"
        if rel_right >= 0.80 and rel_left >= 0.42:
            return "你"
        if neutral_hits > green_hits * 2 and rel_left <= 0.40:
            return partner_name or "对方"
        return "你" if rel_cx >= 0.56 else (partner_name or "对方")

    def wechat_read_messages(self, contact_query: str) -> Dict[str, Any]:
        """微信目标级闭环：列表翻页+拼音检索找人（绝不进搜一搜）、核验右上标题栏、像素辨绿白气泡读最新消息。"""
        q = strip_emoji(contact_query or "").strip()
        if not q:
            return {"ok": False, "error": "你还没告诉我你想看微信里和谁的聊天呢。"}

        self._emit_progress(f"正在微信列表里找和{q}的聊天")
        win = self._find_window("微信")
        if not win:
            launch_res = self.launch_or_focus_app("微信", clear_screen=True, scale_pct=175)
            if not launch_res.get("ok"):
                return launch_res
            win = self._find_window("微信")
        else:
            self.focus_and_scale_window("微信", scale_pct=175, clear_screen=True, allow_launch=False)
            win = self._find_window("微信")

        if not win:
            return {"ok": False, "error": "微信没能成功打开，你可以看看是不是还没在桌面上启动好。"}
        hwnd = win["hwnd"]
        self._last_hwnd = hwnd
        self._last_app_title = "微信"

        # 1. 若停在微信欢迎页（“进入微信”按钮）自动点进去；若处于完全退出需手机“扫码登录”态立刻诚实回报
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        init_snap = self.inspect_window_elements(app_query="", force_ocr=True, sweep_scroll=False)
        init_names = " ".join(e.get("name", "") for e in (init_snap.get("elements") or []))
        if ("扫码登录" in init_names or ("仅传输文件" in init_names and "进入微信" not in init_names)) and "搜索" not in init_names:
            return {
                "ok": False,
                "need_login": True,
                "error": "微信现在停在手机扫码登录界面，还没登进去呢。你先拿手机微信扫一下屏幕上的码登录，我就立刻帮你看聊天记录。",
            }
        if "进入微信" in init_names:
            self._emit_progress("正点击进入微信主界面")
            enter_btn = next((e for e in (init_snap.get("elements") or []) if "进入微信" in e.get("name", "")), None)
            if enter_btn:
                pyautogui.click(enter_btn["center_x"], enter_btn["center_y"])
            deadline = time.monotonic() + 7.0
            while time.monotonic() < deadline:
                time.sleep(0.45)
                chk = self.inspect_window_elements(app_query="", force_ocr=False, sweep_scroll=False)
                chk_names = " ".join(e.get("name", "") for e in (chk.get("elements") or []))
                if "进入微信" not in chk_names and (len(chk.get("elements") or []) >= 3 or "搜索" in chk_names):
                    break

        l, t, r, b = win32gui.GetWindowRect(hwnd)
        win_w = max(1, r - l)
        win_h = max(1, b - t)
        split_x = self._detect_wechat_split_x(hwnd, l, t, r, b)

        # 2. 若左上处于之前的搜索态（有搜一搜/网络结果或搜索词），先按 Esc 退回干净会话列表并滚回顶部
        left_top_rows = self._ocr_region_boxes(
            hwnd,
            (max(0, l + 50), max(0, t + 15), max(l + 150, split_x - 2), max(t + 180, t + int(win_h * 0.35))),
            scale=1.5,
        )
        left_top_joined = " ".join(row[0] for row in left_top_rows)
        if any(k in left_top_joined for k in ("搜索网络", "搜一搜", "聊天记录", "功能")):
            pyautogui.click(l + 120, t + 45)
            time.sleep(0.1)
            pyautogui.press("escape")
            time.sleep(0.25)
            split_x = self._detect_wechat_split_x(hwnd, l, t, r, b)

        # 确保左栏会话列表先在顶部
        list_cx = l + max(85, int((split_x - l) * 0.52))
        list_cy = t + int(win_h * 0.45)
        self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=960, x_frac=(list_cx - l) / float(win_w), y_frac=0.45)
        time.sleep(0.18)

        # 3. 在左栏会话列表中逐屏扫描并匹配真实联系人/群名称（支持同音近音，绝不误点预览行/搜一搜）
        list_box = (
            max(0, l + max(48, int(win_w * 0.025))),
            max(0, t + int(win_h * 0.085)),
            max(l + 180, split_x - 4),
            max(t + 200, b - 14),
        )
        best_match: Optional[Tuple[float, str, int, int, bool]] = None
        seen_contacts: List[str] = []
        near_candidates: List[Tuple[float, str, int, int]] = []

        def _extract_left_contacts(rows: List[Tuple[str, int, int, int, int, int, int]]) -> List[Tuple[str, int, int]]:
            contacts: List[Tuple[str, int, int]] = []
            # 按 ~52px 行带分组，每组保留最靠上、非时间戳且不含消息冒号预览的名称
            bands: List[List[Tuple[str, int, int, int, int, int, int]]] = []
            for row in rows:
                txt = row[0].strip()
                if self._is_wechat_meta_token(txt):
                    continue
                placed = False
                for band in bands:
                    if abs(row[2] - band[0][2]) <= 34:
                        band.append(row)
                        placed = True
                        break
                if not placed:
                    bands.append([row])
            for band in bands:
                band.sort(key=lambda it: (it[4], it[3]))
                top_y = band[0][4]
                for txt, cx, cy, sx0, sy0, _sx1, _sy1 in band:
                    # 忽略同一卡片下方 >14px 的灰色消息预览行（常含冒号或 [视频] 等）
                    if sy0 - top_y > 14 and (":" in txt or "：" in txt or txt.startswith("[")):
                        continue
                    if re.match(r"^\[?\d+条\]?", txt):
                        continue
                    contacts.append((txt, cx, cy))
                    break
            return contacts

        list_x_frac = (list_cx - l) / float(win_w)
        prev_thumb = None
        for page_idx in range(7):
            if self._is_cancelled():
                return self._cancelled_result()
            rows = self._ocr_region_boxes(hwnd, list_box, scale=1.5)
            contacts = _extract_left_contacts(rows)
            for cname, cx, cy in contacts:
                if cname not in seen_contacts:
                    seen_contacts.append(cname)
                sc = _phonetic_name_score(q, cname)
                # 判断是否为同字面（含至少一个字重合或拼音高度匹配）
                exact_char_hit = (
                    _norm_match(q) == _norm_match(cname)
                    or _norm_match(q) in _norm_match(cname)
                    or _norm_match(cname) in _norm_match(q)
                    or len(set(_norm_match(q)) & set(_norm_match(cname))) >= max(1, min(len(q), len(cname)) - 1)
                )
                is_strong_auto = exact_char_hit and sc >= 0.72
                if not is_strong_auto and len(_norm_match(q)) >= 3 and sc >= 0.88:
                    # 3字以上同音姓名如 “洛月余辉” vs “落月余辉” 几乎零歧义，允许直接命中
                    is_strong_auto = True
                if sc >= 0.70:
                    near_candidates.append((sc, cname, cx, cy))
                    if best_match is None or sc > best_match[0]:
                        best_match = (sc, cname, cx, cy, is_strong_auto)
                if is_strong_auto and sc >= 0.88:
                    break

            if best_match and best_match[4] and best_match[0] >= 0.88:
                break

            cur_thumb = self._window_thumb(hwnd, list_box[0], list_box[1], list_box[2], list_box[3])
            if page_idx > 0 and prev_thumb is not None and not self._thumbs_moved(prev_thumb, cur_thumb):
                break
            prev_thumb = cur_thumb
            self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-600, x_frac=list_x_frac, y_frac=0.45)
            time.sleep(0.22)

        # 3b. 如果聊天列表没直接找到高匹配联系人，切进左栏「通讯录」列表再翻看一遍（严禁进搜一搜）
        entered_from_contacts = False
        if best_match is None or not best_match[4]:
            contacts_btn = None
            def _find_contacts_tab() -> Optional[Tuple[int, int]]:
                from pywinauto import Application
                app = Application(backend="uia").connect(handle=hwnd, timeout=1.5)
                dlg = app.window(handle=hwnd)
                for idx_n, ctrl in enumerate(dlg.descendants()):
                    if idx_n > 200:
                        break
                    try:
                        nm = (ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip()
                        if nm in ("通讯录", "Contacts"):
                            rc = ctrl.rectangle()
                            return (rc.left + rc.right) // 2, (rc.top + rc.bottom) // 2
                    except Exception:
                        continue
                return None
            contacts_btn = self._run_uia_with_timeout(_find_contacts_tab, timeout_sec=1.6)
            if contacts_btn is not None:
                pyautogui.click(contacts_btn[0], contacts_btn[1])
                time.sleep(0.45)
                for c_page in range(3):
                    c_rows = self._ocr_region_boxes(hwnd, list_box, scale=1.5)
                    for cname, cx, cy in _extract_left_contacts(c_rows):
                        if cname not in seen_contacts:
                            seen_contacts.append(cname)
                        sc = _phonetic_name_score(q, cname)
                        exact_hit = _norm_match(q) == _norm_match(cname) or _norm_match(q) in _norm_match(cname)
                        strong = exact_hit or (len(_norm_match(q)) >= 3 and sc >= 0.88)
                        if sc >= 0.72:
                            near_candidates.append((sc, cname, cx, cy))
                            if best_match is None or sc > best_match[0]:
                                best_match = (sc, cname, cx, cy, strong)
                        if strong and sc >= 0.88:
                            break
                    if best_match and best_match[4]:
                        break
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-600, x_frac=list_x_frac, y_frac=0.45)
                    time.sleep(0.22)
                if best_match and best_match[4]:
                    pyautogui.click(best_match[2], best_match[3])
                    time.sleep(0.35)
                    send_btn = self._live_find_target_in_window(hwnd, "发消息", region="main")
                    if send_btn:
                        pyautogui.click(send_btn.center_x, send_btn.center_y)
                        time.sleep(0.45)
                        entered_from_contacts = True
                if not entered_from_contacts:
                    # 切回左侧最上聊天图标（通讯录上方 ~52px）保持列表整洁
                    pyautogui.click(contacts_btn[0], max(t + 40, contacts_btn[1] - 52))
                    time.sleep(0.25)

        # 若未发现高把握直接点开的联系人（比如 2 字同音无重合“盐社”仅碰到一个同音“言射”，或根本查无此人），先停下来绝不盲点或混读！
        if best_match is None or not best_match[4]:
            # 先把会话列表拉回顶部保持界面整洁
            for _ in range(4):
                self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=720, x_frac=list_x_frac, y_frac=0.45)
            homophones = sorted({c[1] for c in near_candidates if c[0] >= 0.82}, key=lambda x: x)
            if homophones:
                return {
                    "ok": True,
                    "found": False,
                    "need_confirm_name": True,
                    "queried": q,
                    "candidates": homophones,
                    "summary": (
                        f"我在微信列表里没看到“{q}”，不过看到一个同音的好友叫“{homophones[0]}”。"
                        f"你想看的是不是这个“{homophones[0]}”呀？如果是的话告诉我那两个字或者让我点开就行。"
                    ),
                }
            sample_names = "、".join(seen_contacts[:4])
            hint = f"（列表前面看到有{sample_names}等）" if sample_names else ""
            return {
                "ok": True,
                "found": False,
                "queried": q,
                "seen_contacts": seen_contacts[:10],
                "summary": (
                    f"我在你的微信最近聊天列表里往下翻了一圈，没找到备注叫“{q}”的好友{hint}，"
                    f"为了不把别人的聊天跟他的搞混，我没敢乱点。你可以告诉我他在微信里的准确备注叫什么吗？"
                ),
            }

        _, target_name, click_x, click_y, _ = best_match

        # 4. 点击左栏命中联系人，并严格核对右侧顶部聊天窗口标题！
        header_box = (
            max(0, split_x + 8),
            max(0, t + 6),
            max(split_x + 120, r - 90),
            max(t + 60, t + int(win_h * 0.115)),
        )
        active_title = ""
        header_matched = False
        for attempt in range(2):
            self._force_foreground(hwnd)
            if not (attempt == 0 and entered_from_contacts):
                pyautogui.click(click_x, click_y)
                time.sleep(0.38 if attempt == 0 else 0.45)
            h_rows = self._ocr_region_boxes(hwnd, header_box, scale=1.5)
            # 过滤纯群人数括注如 (12) 和顶栏杂字，取最靠左的真实聊天标题
            h_candidates = [
                row[0].strip()
                for row in sorted(h_rows, key=lambda it: it[3])
                if row[0].strip() and not re.match(r"^[（(]?\d+[)）]?$", row[0].strip())
            ]
            active_title = h_candidates[0] if h_candidates else ""
            if active_title and (
                _phonetic_name_score(target_name, active_title) >= 0.65
                or _norm_match(target_name) in _norm_match(active_title)
                or _norm_match(active_title) in _norm_match(target_name)
            ):
                header_matched = True
                break

        if not header_matched:
            return {
                "ok": False,
                "error": (
                    f"我刚刚尝试在微信列表里点“{target_name}”，但右边窗口顶部还是“{active_title or '没切过去'}”，"
                    f"怕读错别人的聊天记录就先停手了。要不你再让我重新进一次试试？"
                ),
            }

        # 5. 右侧聊天区拉到最底部最新消息（绝不翻陈年旧账！），提取并按气泡颜色分清“我说/对方说”
        right_cx_frac = ((split_x + (r - split_x) * 0.5) - l) / float(win_w)
        for _ in range(2):
            self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-720, x_frac=right_cx_frac, y_frac=0.45)
            time.sleep(0.12)

        msg_box = (
            max(0, split_x + 6),
            max(0, t + int(win_h * 0.105)),
            max(split_x + 150, r - 18),
            max(t + int(win_h * 0.25), t + int(win_h * 0.76)),
        )
        msg_rows, msg_img = self._ocr_region_boxes_with_image(hwnd, msg_box, scale=1.5)
        if not msg_rows:
            return {
                "ok": True,
                "found": True,
                "contact": active_title,
                "messages": [],
                "summary": f"已经打开和{active_title}的聊天窗口了，不过当前这一屏好像是空的，或者最新一条是图片表情。",
            }

        merged_msgs: List[Dict[str, str]] = []
        last_sy1 = -999
        for txt, _cx, _cy, sx0, sy0, sx1, sy1 in msg_rows:
            clean = strip_emoji(txt).strip()
            if not clean:
                continue
            speaker = self._classify_wechat_bubble_speaker(
                msg_img, msg_box, sx0, sy0, sx1, sy1, clean, active_title
            )
            if (
                merged_msgs
                and merged_msgs[-1]["speaker"] == speaker
                and speaker != "时间"
                and (sy0 - last_sy1) <= 34
            ):
                merged_msgs[-1]["text"] += clean
            else:
                merged_msgs.append({"speaker": speaker, "text": clean})
            last_sy1 = sy1

        # 组装自然朋友转述口语（只报最新有内容的几条）
        dialog_items = [m for m in merged_msgs if m["speaker"] != "时间"]
        recent_items = dialog_items[-6:]
        spoken_parts: List[str] = []
        for item in recent_items:
            who = "你" if item["speaker"] == "你" else active_title
            spoken_parts.append(f"{who}说“{item['text'][:60]}”")

        if not spoken_parts:
            return {
                "ok": True,
                "found": True,
                "contact": active_title,
                "messages": merged_msgs,
                "summary": f"已经打开和{active_title}的聊天窗啦，但最新几条好像都是表情或图片，没有文字内容。",
            }

        return {
            "ok": True,
            "found": True,
            "contact": active_title,
            "messages": recent_items,
            "summary": f"已经在微信列表里找到并打开“{active_title}”的聊天窗口啦，最底下的最新几句是：{'；'.join(spoken_parts)}。",
        }

    def _apple_music_current_header(self, hwnd: int, l: int, t: int, r: int, b: int) -> str:
        """读取 Apple Music 右侧主区顶部当前的歌单/页面大标题（用于防点偏误播核验）。"""
        win_w, win_h = max(1, r - l), max(1, b - t)
        # 优先 UIA 读取右侧顶部 Title / Text
        def _uia_title() -> str:
            from pywinauto import Application
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.5)
            dlg = app.window(handle=hwnd)
            cands: List[Tuple[int, str]] = []
            for idx_n, ctrl in enumerate(dlg.descendants()):
                if idx_n > 360:
                    break
                try:
                    ct = ctrl.element_info.control_type or ""
                    if ct not in ("Text", "Heading", "Group"):
                        continue
                    name = strip_emoji((ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip())
                    if not name or len(name) > 50:
                        continue
                    rect = ctrl.rectangle()
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
                    if (cx - l) >= win_w * 0.24 and 45 <= (cy - t) <= win_h * 0.44:
                        cands.append((rect.height(), name))
                except Exception:
                    continue
            cands.sort(key=lambda x: x[0], reverse=True)
            return cands[0][1] if cands else ""

        header = self._run_uia_with_timeout(_uia_title, timeout_sec=2.0) or ""
        if header:
            return header

        head_box = (
            max(0, l + int(win_w * 0.25)),
            max(0, t + 45),
            max(l + int(win_w * 0.35), r - 40),
            max(t + 160, t + int(win_h * 0.45)),
        )
        rows = self._ocr_region_boxes(hwnd, head_box, scale=1.5)
        for txt, _cx, _cy, *_ in rows:
            clean = txt.strip()
            if clean and clean not in ("Play", "Shuffle", "播放", "随机播放", "Recently Added"):
                return clean
        return ""

    # ------------------------------------------------------------------
    # 四级降级核心能力：第 2 顺位 UIA 结构化控件树 + 第 3 顺位键盘焦点结构化导航
    # ------------------------------------------------------------------
    def _get_focused_uia_info(self) -> Dict[str, Any]:
        """毫秒读取当前 Windows 键盘焦点所在控件的真实名称、类型与位置（绝不盲按 Tab）。"""
        def _read_focus() -> Dict[str, Any]:
            from pywinauto.uia_defines import IUIA
            iuia = IUIA()
            elem = iuia.iuia.GetFocusedElement()
            if elem is None:
                return {}
            name = strip_emoji(str(getattr(elem, "CurrentName", "") or "")).strip()
            ct_id = getattr(elem, "CurrentControlType", 0)
            ct_name = str(iuia.known_control_types.get(ct_id, ct_id))
            rect = getattr(elem, "CurrentBoundingRectangle", None)
            box = None
            if rect is not None:
                box = [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
            return {"name": name, "control_type": ct_name, "rect": box}

        return self._run_uia_with_timeout(_read_focus, timeout_sec=1.2) or {}

    def _uia_scroll_to_edge(self, hwnd: int, to_bottom: bool = True) -> bool:
        """第 2 顺位：通过 Windows 原生 UIA ScrollPattern 循环拉到真正的 100% 底部（防 WinUI3 虚拟化长歌单动态加载回弹）。"""
        l, _t, r, _b = win32gui.GetWindowRect(hwnd)
        win_w = max(1, r - l)
        target_pct = 100.0 if to_bottom else 0.0

        def _do_scroll() -> bool:
            from pywinauto import Application
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.5)
            dlg = app.window(handle=hwnd)
            best_scroll = None
            best_area = 0
            for idx_n, ctrl in enumerate(dlg.descendants()):
                if idx_n > 650:
                    break
                try:
                    iface = getattr(ctrl, "iface_scroll", None)
                    if iface is None or not getattr(iface, "CurrentVerticallyScrollable", False):
                        continue
                    rect = ctrl.rectangle()
                    cx = (rect.left + rect.right) // 2
                    if (cx - l) / float(win_w) < 0.22:
                        continue
                    area = max(0, rect.width()) * max(0, rect.height())
                    if area > best_area:
                        best_area = area
                        best_scroll = iface
                except Exception:
                    continue
            if best_scroll is None:
                return False
            # 虚拟化长列表第一次 SetScrollPercent(100) 会触发懒加载导致总高度增长、百分比弹回 70%~85%；
            # 循环拉到底并回读 CurrentVerticalScrollPercent，连续 2 拍稳定在 >=99.4%（或 <=0.6%）才确认真到底！
            stable = 0
            reached_any = False
            for _ in range(12):
                if self._is_cancelled():
                    return False
                try:
                    best_scroll.SetScrollPercent(-1.0, target_pct)
                    reached_any = True
                except Exception:
                    return reached_any
                time.sleep(0.18)
                try:
                    cur_pct = float(best_scroll.CurrentVerticalScrollPercent)
                except Exception:
                    cur_pct = target_pct
                at_edge = (cur_pct >= 99.4) if to_bottom else (cur_pct <= 0.6)
                if at_edge:
                    stable += 1
                    if stable >= 2:
                        return True
                else:
                    stable = 0
            return reached_any

        return bool(self._run_uia_with_timeout(_do_scroll, timeout_sec=5.5))

    def _uia_select_or_invoke_item(
        self,
        hwnd: int,
        target_query: str,
        region: str = "any",
        invoke_item: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """第 2 顺位：在 UIA 结构化控件树中按名称定位目标并用原生 SelectionItem/Invoke 触发（不靠像素盲点）。"""
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        win_w, win_h = max(1, r - l), max(1, b - t)
        reg = (region or "any").strip().lower()

        def _find_and_act() -> Optional[Dict[str, Any]]:
            from pywinauto import Application
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.8)
            dlg = app.window(handle=hwnd)
            best = None
            for idx_n, ctrl in enumerate(dlg.descendants()):
                if idx_n > 700:
                    break
                try:
                    ct = ctrl.element_info.control_type or ""
                    if ct not in ("ListItem", "TreeItem", "Button", "TabItem", "MenuItem", "DataItem", "Hyperlink"):
                        continue
                    name = strip_emoji((ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip())
                    if not name:
                        continue
                    rect = ctrl.rectangle()
                    if rect.width() < 6 or rect.height() < 6:
                        continue
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
                    xr = (cx - l) / float(win_w)
                    if reg in ("left", "sidebar") and xr > 0.30:
                        continue
                    if reg in ("main", "right") and xr < 0.22:
                        continue
                    sc = _phonetic_name_score(target_query, name)
                    if sc >= 0.78 and (best is None or sc > best[0]):
                        best = (sc, name, ct, ctrl, cx, cy)
                except Exception:
                    continue
            if best is None:
                return None
            sc, name, ct, ctrl, cx, cy = best
            acted = ""
            try:
                sel = getattr(ctrl, "iface_selection_item", None)
                if sel is not None:
                    sel.Select()
                    acted = "uia_select"
            except Exception:
                pass
            if invoke_item:
                try:
                    inv = getattr(ctrl, "iface_invoke", None)
                    if inv is not None:
                        inv.Invoke()
                        acted = "uia_invoke"
                except Exception:
                    pass
            if not acted:
                try:
                    ctrl.set_focus()
                    acted = "uia_focus"
                except Exception:
                    pass
            return {"name": name, "control_type": ct, "score": sc, "method": acted, "cx": cx, "cy": cy}

        return self._run_uia_with_timeout(_find_and_act, timeout_sec=2.6)

    def _uia_focus_main_list_item(self, hwnd: int, prefer_last: bool = False) -> Optional[Dict[str, Any]]:
        """把键盘焦点干净地放进右侧主列表中的某个真实列表项，方便紧接着用 End / PageDown / Enter 键盘操控。"""
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        win_w = max(1, r - l)

        def _focus_row() -> Optional[Dict[str, Any]]:
            from pywinauto import Application
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.6)
            dlg = app.window(handle=hwnd)
            rows = []
            for idx_n, ctrl in enumerate(dlg.descendants()):
                if idx_n > 750:
                    break
                try:
                    ct = ctrl.element_info.control_type or ""
                    if ct not in ("ListItem", "DataItem"):
                        continue
                    rect = ctrl.rectangle()
                    cx = (rect.left + rect.right) // 2
                    cy = (rect.top + rect.bottom) // 2
                    if (cx - l) / float(win_w) < 0.24 or rect.height() < 16 or cy < t + 85 or cy > b - 8:
                        continue
                    nm = strip_emoji((ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip())
                    if not nm or re.search(r"(?:^\d+\s*首歌曲|\d+\s*songs?|小时\s*\d+\s*分钟)", nm, re.I):
                        continue
                    rows.append((cy, nm, ctrl, rect))
                except Exception:
                    continue
            if not rows:
                return None
            rows.sort(key=lambda x: x[0])
            pick = rows[-1] if prefer_last else rows[0]
            cy, nm, ctrl, rect = pick
            try:
                sel = getattr(ctrl, "iface_selection_item", None)
                if sel is not None:
                    sel.Select()
            except Exception:
                pass
            try:
                ctrl.set_focus()
            except Exception:
                pass
            return {
                "name": nm,
                "cy": cy,
                "safe_x": max(l + int(win_w * 0.34), min(rect.left + 135, l + int(win_w * 0.44))),
            }

        return self._run_uia_with_timeout(_focus_row, timeout_sec=2.2)

    def structured_nav(
        self,
        app_query: str = "",
        action: str = "read_focus",
        target_text: str = "",
        region: str = "any",
        max_steps: int = 12,
    ) -> Dict[str, Any]:
        """第 2/3 顺位统一无障碍结构化操控：优先 UIA 控件树精准选中/滚动，降级为带焦点朗读的 Tab/方向键/End/Ctrl+F 键盘导航。"""
        if self._is_cancelled():
            return self._cancelled_result()
        hwnd = self._last_hwnd or win32gui.GetForegroundWindow()
        if app_query:
            win = self._find_window(app_query)
            if win:
                hwnd = win["hwnd"]
                self._force_foreground(hwnd)
                time.sleep(0.18)
        if not hwnd or not win32gui.IsWindow(hwnd):
            return {"ok": False, "error": "眼前还没有可切换焦点的窗口。"}
        self._last_hwnd = hwnd
        act = (action or "read_focus").strip().lower()
        q = strip_emoji(target_text or "").strip()

        if act == "read_focus":
            info = self._get_focused_uia_info()
            nm = info.get("name") or "未命名区域"
            return {"ok": True, "tier": "uia_focus", "focus": info, "summary": f"当前键盘停在“{nm}”这里。"}

        if act in ("select", "invoke") and q:
            hit = self._uia_select_or_invoke_item(hwnd, q, region=region, invoke_item=(act == "invoke"))
            if hit:
                if hit.get("method") == "uia_focus" and act == "invoke":
                    pyautogui.press("enter")
                return {
                    "ok": True,
                    "tier": "uia_structured",
                    "matched": hit["name"],
                    "method": hit["method"],
                    "summary": f"已经通过结构化按钮定位并打开“{hit['name']}”啦。",
                }
            # 降级为第 3 顺位 Tab 焦点切换查找
            act = "tab_find"

        if act == "tab_find" and q:
            self._force_foreground(hwnd)
            visited: List[str] = []
            steps = max(2, min(20, int(max_steps or 12)))
            for _ in range(steps):
                if self._is_cancelled():
                    return self._cancelled_result()
                pyautogui.press("tab")
                time.sleep(0.10)
                info = self._get_focused_uia_info()
                nm = info.get("name") or ""
                if nm and nm not in visited:
                    visited.append(nm)
                if nm and _phonetic_name_score(q, nm) >= 0.78:
                    pyautogui.press("enter")
                    return {
                        "ok": True,
                        "tier": "keyboard_tab",
                        "matched": nm,
                        "visited": visited[:10],
                        "summary": f"已经通过键盘焦点切到“{nm}”并确认打开啦。",
                    }
            return {
                "ok": False,
                "tier": "keyboard_tab",
                "visited": visited[:10],
                "error": f"按键盘依次切了 {steps} 个按钮，没碰到叫“{q}”的选项。",
            }

        if act in ("jump_bottom", "jump_top"):
            to_bottom = act == "jump_bottom"
            self._force_foreground(hwnd)
            if self._uia_scroll_to_edge(hwnd, to_bottom=to_bottom):
                time.sleep(0.25)
                return {
                    "ok": True,
                    "tier": "uia_scroll_pattern",
                    "summary": f"已经一步把列表拉到{'最底下' if to_bottom else '最上面'}了。",
                }
            # 降级第 3 顺位：聚焦主列表 + End/Home + PageDown/PageUp
            self._uia_focus_main_list_item(hwnd, prefer_last=to_bottom)
            key_edge = "end" if to_bottom else "home"
            key_page = "pagedown" if to_bottom else "pageup"
            pyautogui.hotkey("ctrl", key_edge)
            time.sleep(0.18)
            pyautogui.press(key_edge)
            time.sleep(0.18)
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            still = 0
            for _ in range(max(4, min(28, int(max_steps or 16)))):
                if self._is_cancelled():
                    return self._cancelled_result()
                t0_img = self._window_thumb(hwnd, l, t, r, b)
                pyautogui.press(key_page)
                time.sleep(0.16)
                t1_img = self._window_thumb(hwnd, l, t, r, b)
                if t0_img is not None and not self._thumbs_moved(t0_img, t1_img):
                    still += 1
                    if still >= 2:
                        break
                else:
                    still = 0
            info = self._get_focused_uia_info()
            return {
                "ok": True,
                "tier": "keyboard_nav",
                "focus": info,
                "summary": f"已经用键盘翻到{'最底下' if to_bottom else '最上面'}啦。",
            }

        if act == "search" and q:
            self._force_foreground(hwnd)
            pyautogui.hotkey("ctrl", "f")
            time.sleep(0.25)
            self.type_text(q, press_enter=True, clear_first=True)
            time.sleep(0.8)
            return {"ok": True, "tier": "keyboard_search", "query": q, "summary": f"已经在窗口搜索框里输入“{q}”并开始搜了。"}

        return {"ok": False, "error": f"不支持的键盘结构化导航动作：{act}"}

    @staticmethod
    def _is_apple_music_footer_row(name: str) -> bool:
        s = (name or "").strip()
        if not s:
            return True
        if re.search(r"(?:\d+\s*首歌曲|\d+\s*songs?|\d+\s*小时|\d+\s*分钟|\d+\s*hours?|\d+\s*minutes?\s*$|updated\s+\w+\s+ago)", s, re.I):
            # 注意：真实歌曲行包含 "Track 1 ... 3 minutes, 40 seconds"，只排除纯摘要行（如 "148 songs, 9 hours"）
            if not re.search(r"(?:^Track\s+\d+\b|\b\d+\s*minutes?,?\s*\d+\s*seconds?\b|\b\d+\s*分\s*\d+\s*秒)", s, re.I):
                return True
        if s in ("播放", "随机播放", "Play", "Shuffle", "歌曲", "艺人", "专辑", "时间", "Song", "Artist", "Album", "Time", "Download", "Share", "Content", "More"):
            return True
        return False

    @classmethod
    def _is_apple_music_track_row(cls, name: str) -> bool:
        """严格判别是否为 Apple Music 真实歌曲行（含 Track 编号或曲长），彻底剔除内嵌的歌手超链接（如 HIMEHINA/kobasolo）！"""
        s = (name or "").strip()
        if not s or cls._is_apple_music_footer_row(s):
            return False
        if re.search(
            r"(?:^Track\s+\d+\b|\b\d+\s*minutes?,?\s*\d*\s*seconds?\b|\b\d+\s*seconds?\b|\b\d+\s*分\s*\d*\s*秒|\b\d+:\d{2}\b)",
            s,
            re.I,
        ):
            return True
        return False

    def _uia_play_apple_music_track(self, hwnd: int, target_name: str) -> Optional[str]:
        """第 2 顺位精准结构化起播：锁定真实歌曲 ListItem 本体，优先 Invoke 行内自带 Play 按钮，彻底避开歌手超链接！"""
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        win_w = max(1, r - l)

        def _try_play() -> Optional[str]:
            from pywinauto import Application
            app = Application(backend="uia").connect(handle=hwnd, timeout=1.6)
            dlg = app.window(handle=hwnd)
            best = None
            deadline = time.monotonic() + 2.4
            for idx_n, ctrl in enumerate(dlg.descendants()):
                if idx_n > 2600 or time.monotonic() > deadline:
                    break
                try:
                    ct = ctrl.element_info.control_type or ""
                    if ct not in ("ListItem", "DataItem"):
                        continue
                    rect = ctrl.rectangle()
                    if rect.width() < 80 or rect.height() < 18:
                        continue
                    cx = (rect.left + rect.right) // 2
                    if (cx - l) / float(win_w) < 0.24:
                        continue
                    nm = strip_emoji((ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip())
                    if not self._is_apple_music_track_row(nm):
                        continue
                    sc = _phonetic_name_score(target_name, nm)
                    if sc >= 0.80 and (best is None or sc > best[0]):
                        best = (sc, nm, ctrl)
                except Exception:
                    continue
            if best is None:
                return None
            _sc, _nm, row_ctrl = best
            # 1. 优先选中并聚焦该歌曲行本体，触发行内隐藏 Play 按钮显示
            try:
                sel = getattr(row_ctrl, "iface_selection_item", None)
                if sel is not None:
                    sel.Select()
            except Exception:
                pass
            try:
                row_ctrl.set_focus()
            except Exception:
                pass
            # 2. 查找该歌曲行内部的原生 Play 按钮直接 Invoke()（零鼠标坐标，100% 不点歪到歌手链接！）
            try:
                for sub in row_ctrl.descendants():
                    sct = sub.element_info.control_type or ""
                    if sct != "Button":
                        continue
                    snm = (sub.window_text() or getattr(sub.element_info, "name", "") or "").strip().lower()
                    if ("play" in snm or "播放" in snm) and "shuffle" not in snm and "随机" not in snm:
                        inv = getattr(sub, "iface_invoke", None)
                        if inv is not None:
                            inv.Invoke()
                            return "uia_row_play_invoke"
            except Exception:
                pass
            # 3. 退而对行本体尝试 Invoke 或返回已聚焦待 Enter
            try:
                inv = getattr(row_ctrl, "iface_invoke", None)
                if inv is not None:
                    inv.Invoke()
                    return "uia_row_invoke"
            except Exception:
                pass
            return "uia_row_selected_enter"

        return self._run_uia_with_timeout(_try_play, timeout_sec=3.0)

    def music_play_control(
        self,
        goal: str = "",
        playlist_query: str = "",
        song_query: str = "",
        position: str = "",
    ) -> Dict[str, Any]:
        """苹果音乐四级降级闭环：
        👀 全局看清状态 → 🥇 明确歌名优先协议直达 → 🥈 UIA 结构化选歌单与 ScrollPattern(100%)
        → 🥉 键盘聚焦 + End/Ctrl+End/PageDown 翻到底 + Enter 启播 → 🆘 最后才像素双击兜底 + SMTC 真声核验。
        全程实时响应急停信号，绝不抢鼠标、绝不瞎滚半山腰。
        """
        if self._is_cancelled():
            return self._cancelled_result()
        goal_txt = strip_emoji(goal or "").strip()
        p_raw = strip_emoji(playlist_query or "").strip()
        s_raw = strip_emoji(song_query or "").strip().strip("《》\"'")
        pos = (position or "").strip().lower()
        tier_trace: List[str] = []

        if not pos and any(k in goal_txt for k in ("最后一首", "最后1首", "最底", "最新添加", "末尾")):
            pos = "last"
        elif not pos and any(k in goal_txt for k in ("第一首", "第1首", "开头", "最前面")):
            pos = "first"

        if p_raw:
            pl = p_raw.lower()
            if any(k in pl for k in ("最喜欢", "我喜欢", "喜爱歌曲", "红心", "收藏")):
                p_raw = "喜爱歌曲"
            elif any(k in pl for k in ("system small", "systemsmo", "systemo")):
                p_raw = "systemo"

        sysmedia = getattr(self, "sysmedia", None)

        # 🥇 第 1 顺位（协议直达）：若是明确点单曲且没限定特定个人歌单（例如“播放加州旅馆”），优先用官方 music:// 协议一步直达！
        if s_raw and not p_raw:
            try:
                from app.actuators.media_library_service import MediaLibraryService
                deep = MediaLibraryService._lookup_itunes_deep_link(s_raw)
                if deep and not self._is_cancelled():
                    self._emit_progress(f"已找到《{s_raw}》的直达入口，正打开苹果音乐播放")
                    os.startfile(deep)
                    tier_trace.append("tier1_deeplink")
                    time.sleep(2.2)
            except Exception:
                pass

        self._emit_progress(f"正在打开苹果音乐{('并查看《' + p_raw + '》歌单') if p_raw else ''}")
        win = self._find_window("Apple Music")
        if not win:
            res = self.launch_or_focus_app("Apple Music", clear_screen=False, scale_pct=175)
            if not res.get("ok"):
                return res
            win = self._find_window("Apple Music")
        else:
            self.focus_and_scale_window("Apple Music", scale_pct=175, clear_screen=False, allow_launch=False)
            win = self._find_window("Apple Music")

        if self._is_cancelled():
            return self._cancelled_result()
        if not win:
            return {"ok": False, "error": "苹果音乐好像没打开成功，你看一下电脑里是不是安装好了。"}

        hwnd = win["hwnd"]
        self._last_hwnd = hwnd
        self._last_app_title = "Apple Music"
        self._force_foreground(hwnd)
        time.sleep(0.25)

        l, t, r, b = win32gui.GetWindowRect(hwnd)
        win_w, win_h = max(1, r - l), max(1, b - t)

        # 明确单曲无歌单：若第 1 顺位未直接放起，改用 🥉 第 3 顺位（Ctrl+F 搜索框）一步定位，绝不盲滚！
        if s_raw and not p_raw:
            if sysmedia is not None:
                try:
                    sm = sysmedia.media_control("status")
                    if sm.get("playing") and _norm_match(s_raw) in _norm_match(str(sm.get("title", ""))):
                        return {
                            "ok": True,
                            "tier_trace": tier_trace,
                            "playing": True,
                            "title": sm.get("title", s_raw),
                            "artist": sm.get("artist", ""),
                            "summary": f"已经帮你放上《{sm.get('title', s_raw)}》啦。",
                        }
                except Exception:
                    pass
            self._emit_progress(f"正在用苹果音乐搜索框直接找《{s_raw}》")
            tier_trace.append("tier3_ctrl_f_search")
            self.structured_nav(app_query="", action="search", target_text=s_raw)
            time.sleep(1.3)
            if self._is_cancelled():
                return self._cancelled_result()

        # 👀 全局把握 + 🥈 第 2 顺位进入目标歌单（UIA 结构化选歌单优先，失败再降级像素点击）
        if p_raw:
            cur_head = self._apple_music_current_header(hwnd, l, t, r, b)
            already_in = bool(
                cur_head and (_phonetic_name_score(p_raw, cur_head) >= 0.78 or p_raw.lower() in cur_head.lower())
            )
            if already_in:
                tier_trace.append("global_header_already_matched")
            else:
                # 🥈 第 2 顺位：优先 UIA 结构化控件树直接 Select/Invoke 左侧歌单，绝不盲点坐标！
                uia_pl = self._uia_select_or_invoke_item(hwnd, p_raw, region="left", invoke_item=True)
                if uia_pl is not None:
                    tier_trace.append(f"tier2_{uia_pl.get('method', 'uia')}")
                    time.sleep(0.65)
                    cur_head = self._apple_music_current_header(hwnd, l, t, r, b)
                    if _phonetic_name_score(p_raw, cur_head) < 0.72 and p_raw.lower() not in cur_head.lower():
                        # 某些 WinUI3 NavigationViewItem 只接受焦点+回车或单击确认
                        pyautogui.press("enter")
                        time.sleep(0.55)
                        cur_head = self._apple_music_current_header(hwnd, l, t, r, b)

                # 🆘 若第 2 顺位仍未切进目标歌单，才降级到第 4 顺位像素精准点击左栏歌单
                if _phonetic_name_score(p_raw, cur_head) < 0.72 and p_raw.lower() not in cur_head.lower():
                    if self._is_cancelled():
                        return self._cancelled_result()
                    left_box = (max(0, l + 4), max(0, t + 45), max(l + 150, l + int(win_w * 0.26)), max(t + 200, b - 15))
                    rows = self._ocr_region_boxes(hwnd, left_box, scale=1.5)
                    best_ocr: Optional[Tuple[float, int, int, str]] = None
                    for txt, cx, cy, *_ in rows:
                        sc = _phonetic_name_score(p_raw, txt)
                        if sc >= 0.75 and (best_ocr is None or sc > best_ocr[0]):
                            best_ocr = (sc, cx, cy, txt)
                    if best_ocr is None and uia_pl is not None:
                        best_ocr = (uia_pl["score"], uia_pl["cx"], uia_pl["cy"], uia_pl["name"])
                    if best_ocr is None:
                        return {
                            "ok": False,
                            "tier_trace": tier_trace,
                            "error": f"我在苹果音乐左侧歌单列表里仔细看了一遍，没看到叫“{p_raw}”的歌单，要不你跟我核对一下歌单准确名字？",
                        }
                    tier_trace.append("tier4_sidebar_click")
                    pyautogui.click(best_ocr[1], best_ocr[2])
                    time.sleep(0.75)
                    cur_head = self._apple_music_current_header(hwnd, l, t, r, b)
                    if _phonetic_name_score(p_raw, cur_head) < 0.72 and p_raw.lower() not in cur_head.lower():
                        return {
                            "ok": False,
                            "tier_trace": tier_trace,
                            "current_header": cur_head,
                            "error": f"我点完歌单后画面停在“{cur_head or '别的页面'}”，没切进“{p_raw}”，为了不放错歌我先停下来了。",
                        }

        def _collect_main_tracks() -> List[Dict[str, Any]]:
            """优先 UIA 只抓取右侧真实歌曲行（含 Track/时长特征，彻底剔除 HIMEHINA 等歌手超链接），兜底 OCR 同样避开歌手列。"""
            def _uia_tracks() -> List[Dict[str, Any]]:
                from pywinauto import Application
                app = Application(backend="uia").connect(handle=hwnd, timeout=1.8)
                dlg = app.window(handle=hwnd)
                strict_rows: List[Dict[str, Any]] = []
                deadline = time.monotonic() + 3.0
                for idx_n, ctrl in enumerate(dlg.descendants()):
                    if idx_n > 2600 or time.monotonic() > deadline:
                        break
                    try:
                        ct = ctrl.element_info.control_type or ""
                        if ct not in ("ListItem", "DataItem"):
                            continue
                        rect = ctrl.rectangle()
                        cx = (rect.left + rect.right) // 2
                        cy = (rect.top + rect.bottom) // 2
                        if (cx - l) / float(win_w) < 0.24 or rect.height() < 18 or rect.width() < 120:
                            continue
                        if cy < t + 90 or cy > b - 8:
                            continue
                        nm = strip_emoji((ctrl.window_text() or getattr(ctrl.element_info, "name", "") or "").strip())
                        if not self._is_apple_music_track_row(nm):
                            continue
                        # 关键防护：点击坐标锁死在最左侧专辑封面/播放三角图标上 (rect.left + 28)，彻底避开右侧歌手超链接！
                        play_icon_x = min(rect.left + 28, l + int(win_w * 0.33))
                        strict_rows.append({"name": nm, "click_x": play_icon_x, "click_y": cy, "source": "uia_track"})
                    except Exception:
                        continue
                strict_rows.sort(key=lambda it: it["click_y"])
                return strict_rows

            tracks = self._run_uia_with_timeout(_uia_tracks, timeout_sec=3.5) or []
            if tracks:
                return tracks

            # 👀 全局 OCR 兜底曲目列表（只取最左歌曲名列，避开右侧歌手与时长列）
            main_box = (max(0, l + int(win_w * 0.27)), max(0, t + int(win_h * 0.20)), max(l + 300, l + int(win_w * 0.54)), max(t + 260, b - 12))
            o_rows = self._ocr_region_boxes(hwnd, main_box, scale=1.5)
            out_ocr: List[Dict[str, Any]] = []
            for txt, cx, cy, sx0, _sy0, _sx1, _sy1 in o_rows:
                clean_t = txt.strip()
                if re.match(r"^\d+:\d{2}$", clean_t) or self._is_apple_music_footer_row(clean_t):
                    continue
                out_ocr.append({"name": clean_t, "click_x": max(l + int(win_w * 0.27), sx0 - 18), "click_y": cy, "source": "ocr"})
            out_ocr.sort(key=lambda it: it["click_y"])
            return out_ocr

        # 2. 定位最后一首（🥈 UIA ScrollPattern 循环锁死 100% 底部 → 🥉 仅未到底时键盘 End/PageDown 补齐 → 🆘 滚轮兜底）
        if pos == "last":
            if self._is_cancelled():
                return self._cancelled_result()
            self._emit_progress(f"已经进到{p_raw or '歌单'}了，正循环拉到真正的最底下找最后一首歌")

            bottom_box = (l + int(win_w * 0.26), t + int(win_h * 0.40), r - 18, b - 10)

            # 🥈 第 2 顺位：循环调用 UIA ScrollPattern(100%) 直到虚拟化容器真正稳定在 >=99.4%
            uia_scrolled = self._uia_scroll_to_edge(hwnd, to_bottom=True)
            if uia_scrolled:
                tier_trace.append("tier2_uia_scroll_100pct")
                time.sleep(0.30)

            # 核查一次：如果第 2 顺位未拉到底（或还要最后再顶一下底），走第 3 顺位键盘 End/PageDown，绝不盲目空转 45 轮
            need_more_scroll = not uia_scrolled
            if not need_more_scroll:
                # 轻试一格向下滚确认已锁死在真底部（如果画面纹丝不动直接跳过长循环，省 10 秒！）
                t_chk0 = self._window_thumb(hwnd, *bottom_box)
                self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-1200, x_frac=0.42, y_frac=0.62)
                time.sleep(0.18)
                t_chk1 = self._window_thumb(hwnd, *bottom_box)
                if t_chk0 is not None and self._thumbs_moved(t_chk0, t_chk1):
                    need_more_scroll = True

            if need_more_scroll:
                focused_row = self._uia_focus_main_list_item(hwnd, prefer_last=True)
                if focused_row is None:
                    pyautogui.click(l + int(win_w * 0.30), t + int(win_h * 0.45))
                    time.sleep(0.15)
                tier_trace.append("tier3_keyboard_end_pagedown")
                pyautogui.hotkey("ctrl", "end")
                time.sleep(0.20)
                pyautogui.press("end")
                time.sleep(0.20)

                still_cnt = 0
                for _ in range(28):
                    if self._is_cancelled():
                        return self._cancelled_result()
                    t_before = self._window_thumb(hwnd, *bottom_box)
                    pyautogui.press("pagedown")
                    time.sleep(0.15)
                    t_after = self._window_thumb(hwnd, *bottom_box)
                    if t_before is not None and not self._thumbs_moved(t_before, t_after):
                        still_cnt += 1
                        if still_cnt >= 2:
                            break
                    else:
                        still_cnt = 0

                pyautogui.moveTo(l + int(win_w * 0.42), t + int(win_h * 0.62), duration=0.0)
                wheel_still = 0
                wheel_moved_any = False
                for _ in range(45):
                    if self._is_cancelled():
                        return self._cancelled_result()
                    t_before = self._window_thumb(hwnd, *bottom_box)
                    self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-1200, x_frac=0.42, y_frac=0.62)
                    time.sleep(0.12)
                    t_after = self._window_thumb(hwnd, *bottom_box)
                    if t_before is not None and not self._thumbs_moved(t_before, t_after):
                        wheel_still += 1
                        if wheel_still >= 3:
                            break
                    else:
                        wheel_moved_any = True
                        wheel_still = 0
                if wheel_moved_any:
                    tier_trace.append("tier4_wheel_finish_bottom")
                time.sleep(0.28)

        elif pos == "first":
            if self._is_cancelled():
                return self._cancelled_result()
            if not self._uia_scroll_to_edge(hwnd, to_bottom=False):
                self._uia_focus_main_list_item(hwnd, prefer_last=False)
                pyautogui.hotkey("ctrl", "home")
                pyautogui.press("home")
                time.sleep(0.2)

        if self._is_cancelled():
            return self._cancelled_result()

        # 👀 全局确认目标行：收集当前屏（已拉到最底）所有真实曲目
        chosen_track: Optional[Dict[str, Any]] = None
        visible_tracks: List[Dict[str, Any]] = []
        if pos == "last":
            visible_tracks = _collect_main_tracks()
            if visible_tracks:
                chosen_track = visible_tracks[-1]
        elif pos == "first":
            visible_tracks = _collect_main_tracks()
            if visible_tracks:
                chosen_track = visible_tracks[0]
        elif s_raw:
            for scroll_round in range(6):
                if self._is_cancelled():
                    return self._cancelled_result()
                visible_tracks = _collect_main_tracks()
                best_t: Optional[Tuple[float, Dict[str, Any]]] = None
                for tr in visible_tracks:
                    sc = _phonetic_name_score(s_raw, tr["name"])
                    if sc >= 0.72 and (best_t is None or sc > best_t[0]):
                        best_t = (sc, tr)
                if best_t:
                    chosen_track = best_t[1]
                    break
                if scroll_round < 5:
                    pyautogui.press("pagedown")
                    time.sleep(0.22)
        else:
            visible_tracks = _collect_main_tracks()
            if visible_tracks:
                chosen_track = visible_tracks[0]

        if chosen_track is None:
            return {
                "ok": False,
                "tier_trace": tier_trace,
                "error": f"已经进到“{p_raw or '苹果音乐'}”里面了，不过没认出要播的那首歌，你可以告诉我具体的歌名吗？",
            }

        if self._is_cancelled():
            return self._cancelled_result()

        # 3. 起播：🥈 优先触发该歌曲行内原生 Play 按钮 Invoke()，其次行本体选中+回车，最后才双击最左侧封面播放角（绝不碰歌手链接！）
        self._force_foreground(hwnd)
        target_name = chosen_track["name"]
        play_method = self._uia_play_apple_music_track(hwnd, target_name)
        if play_method == "uia_row_play_invoke":
            tier_trace.append("tier2_uia_row_play_invoke")
        elif play_method == "uia_row_invoke":
            tier_trace.append("tier2_uia_row_invoke")
        elif play_method == "uia_row_selected_enter":
            tier_trace.append("tier3_row_select_enter")
            pyautogui.press("enter")
        else:
            tier_trace.append("tier4_cover_play_click")
            pyautogui.moveTo(chosen_track["click_x"], chosen_track["click_y"], duration=0.05)
            time.sleep(0.14)
            pyautogui.doubleClick(chosen_track["click_x"], chosen_track["click_y"])

        # 4. 🥇 第 1 顺位 SMTC 真声核验（最多 3 秒，全程响应急停）
        now_playing: Dict[str, Any] = {}
        fallback_clicked = False
        for wait_i in range(7):
            if self._is_cancelled():
                return self._cancelled_result()
            time.sleep(0.42)
            if sysmedia is not None:
                try:
                    smtc = sysmedia.media_control("status")
                    now_playing = smtc
                    if smtc.get("playing"):
                        sm_title = smtc.get("title") or ""
                        if not sm_title or _norm_match(sm_title) in _norm_match(target_name) or _norm_match(target_name) in _norm_match(sm_title) or wait_i >= 4:
                            break
                except Exception:
                    pass
            if wait_i == 2 and not fallback_clicked:
                fallback_clicked = True
                tier_trace.append("tier4_cover_play_retry")
                self._force_foreground(hwnd)
                # 悬停在专辑封面最左侧播放三角上单击/双击，彻底避开歌手超链接！
                pyautogui.moveTo(chosen_track["click_x"], chosen_track["click_y"], duration=0.05)
                time.sleep(0.16)
                pyautogui.click(chosen_track["click_x"], chosen_track["click_y"])
                time.sleep(0.12)
                pyautogui.doubleClick(chosen_track["click_x"], chosen_track["click_y"])
            elif wait_i == 4:
                pyautogui.press("enter")

        bottom_preview = [t_row["name"] for t_row in visible_tracks[-3:]]
        if sysmedia is not None and not now_playing.get("playing"):
            return {
                "ok": False,
                "tier_trace": tier_trace,
                "track_clicked": target_name,
                "bottom_tracks_preview": bottom_preview,
                "error": f"我已经拉到最底下点到《{target_name}》这首歌了，不过系统声音好像还没响起来，要不我再帮你按一次播放？",
            }

        song_title = strip_emoji(str(now_playing.get("title") or target_name)).strip()
        song_title = re.sub(r"^Track\s+\d+\s+", "", song_title, flags=re.IGNORECASE)
        artist = strip_emoji(str(now_playing.get("artist") or "")).strip()
        who = f"{artist}的" if artist else ""
        pl_desc = f"你的《{p_raw}》歌单里" if p_raw else "苹果音乐里"
        pos_desc = "最后一首" if pos == "last" else ("第一首" if pos == "first" else "")
        return {
            "ok": True,
            "tier_trace": tier_trace,
            "playlist": p_raw,
            "playing": True,
            "title": song_title,
            "artist": artist,
            "bottom_tracks_preview": bottom_preview,
            "summary": f"已经进到{pl_desc}并翻到最底下，帮你放上{pos_desc}{who}《{song_title}》啦。",
        }

    def steam_list_games(self) -> Dict[str, Any]:
        """Steam 目标级闭环：自动进主窗、精准切片点中顶部“库”、读取左栏全部已安装/拥有游戏。"""
        self._emit_progress("正在打开 Steam 查看你的游戏库")
        win = self._find_window("Steam")
        if not win:
            res = self.launch_or_focus_app("Steam", clear_screen=True, scale_pct=175)
            if not res.get("ok"):
                return res
            win = self._find_window("Steam")
        else:
            self.focus_and_scale_window("Steam", scale_pct=175, clear_screen=True, allow_launch=False)
            win = self._find_window("Steam")

        if not win:
            return {"ok": False, "error": "Steam 好像还没打开成功，等它启动完你再叫我看。"}
        hwnd = win["hwnd"]
        self._last_hwnd = hwnd
        self._last_app_title = "Steam"
        raw_t = self._safe_window_title(hwnd)
        if "登录" in raw_t or "sign in" in raw_t.lower():
            return {
                "ok": False,
                "need_login": True,
                "error": "Steam 现在还停在登录账号这一步，需要你自己先登进去或者把密码告诉我。",
            }

        self._force_foreground(hwnd)
        time.sleep(0.25)
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        win_w, win_h = max(1, r - l), max(1, b - t)

        # 1. 在顶部大导航条（商店 | 库 | 社区）2x 精度切片点中“库”（绝不偏到相邻“社区”）
        nav_box = (
            max(0, l + 40),
            max(0, t + 24),
            max(l + 280, l + int(win_w * 0.62)),
            max(t + 115, t + int(win_h * 0.16)),
        )
        nav_rows = self._ocr_region_boxes(hwnd, nav_box, scale=2.0)
        lib_x, lib_y = None, None
        for txt, cx, cy, sx0, _sy0, sx1, _sy1 in nav_rows:
            if txt.strip() in ("库", "LIBRARY"):
                lib_x, lib_y = cx, cy
                break
            if re.search(r"(?:商店|^)\s*库(?:\s*社区|$|\s)", txt):
                lib_x = self._refine_ocr_subbox_x("库", txt, sx0, sx1)
                lib_y = cy
                break

        if lib_x is not None and lib_y is not None:
            pyautogui.click(lib_x, lib_y)
            time.sleep(0.75)

        # 2. 扫描左栏游戏树（2x 高清裁剪）
        tree_box = (
            max(0, l + 6),
            max(0, t + int(win_h * 0.15)),
            max(l + 180, l + int(win_w * 0.25)),
            max(t + 250, b - 32),
        )
        ignore_words = {
            "主页", "收藏", "全部", "游戏", "软件", "工具", "原声带", "添加游戏",
            "下载", "管理", "按名称搜索", "搜索", "最近玩过", "已安装", "商店", "库", "社区",
            "游戏和软件", "HOME", "COLLECTIONS", "ALL", "GAMES", "TOOLS", "DOWNLOADS",
        }
        games: List[str] = []
        seen_norm: set = set()
        for scroll_i in range(2):
            rows = self._ocr_region_boxes(hwnd, tree_box, scale=2.0)
            for txt, _cx, _cy, *_ in rows:
                clean = strip_emoji(txt).strip("·•-| ")
                if not clean or len(clean) <= 1:
                    continue
                if clean in ignore_words or clean.upper() in ignore_words:
                    continue
                if re.match(r"^(?:全部|游戏)\s*\(\d+\)$", clean) or re.match(r"^\d+$", clean):
                    continue
                nk = _norm_match(clean)
                if not nk or nk in seen_norm:
                    continue
                seen_norm.add(nk)
                games.append(clean)
            if scroll_i == 0 and len(games) >= 4:
                # 再轻轻往下拉一点看有没有漏掉更多已安装游戏
                prev_t = self._window_thumb(hwnd, tree_box[0], tree_box[1], tree_box[2], tree_box[3])
                self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=-480, x_frac=0.12, y_frac=0.50)
                time.sleep(0.18)
                cur_t = self._window_thumb(hwnd, tree_box[0], tree_box[1], tree_box[2], tree_box[3])
                if prev_t is not None and not self._thumbs_moved(prev_t, cur_t):
                    break
            else:
                break

        # 滚回左栏顶部
        self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=600, x_frac=0.12, y_frac=0.50)

        if not games:
            return {
                "ok": False,
                "error": "我已经打开 Steam 啦，不过左边游戏列表暂时没认出来，可能页面还没加载完，要不你等两秒再让我看一次？",
            }

        return {
            "ok": True,
            "games": games,
            "count": len(games),
            "summary": f"已经帮你点进 Steam 游戏库看啦，这里一共列出了 {len(games)} 款游戏，分别是：{'、'.join(games[:10])}。",
        }
