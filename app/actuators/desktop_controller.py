"""场景三执行器：桌面软件置顶免打扰、安全放大(175%-200%)与复原、UIA+OCR双层控窗、弹窗抑制与微信附件查找。"""
from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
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

import pyautogui
import win32api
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

# 中文软件别名映射到常见窗口标题/进程/快捷方式关键词
_APP_ALIASES: Dict[str, List[str]] = {
    "微信": ["微信", "wechat", "weixin"],
    "qq": ["qq", "tencent qq"],
    "记事本": ["记事本", "notepad"],
    "计算器": ["计算器", "calculator", "calc"],
    "浏览器": ["chrome", "edge", "google chrome", "microsoft edge"],
    "谷歌浏览器": ["chrome", "google chrome"],
    "表格": ["excel", "wps表格"],
    "文档": ["word", "wps文字"],
    "音乐": ["网易云音乐", "qq音乐", "cloudmusic", "spotify"],
    "资源管理器": ["文件资源管理器", "explorer"],
}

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
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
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
        self._scaled_windows: Dict[int, Dict[str, Any]] = {}  # hwnd -> original rect & zoom steps
        self._popup_stop = threading.Event()
        self._popup_thread: Optional[threading.Thread] = None

        self.snapshots.register_window_undo_hook(self._undo_window_scale)
        atexit.register(self.restore_all_scaled_windows)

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
                if (r - l) < 120 or (b - t) < 80:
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

    def _resolve_app_executable(self, app_query: str) -> Optional[str]:
        """多通道精准定位本机已安装软件（注册表 + 标准目录 + 桌面/开始菜单快捷方式 + PATH）。"""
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

        # 4. 直接尝试系统 PATH（如 notepad / calc / mspaint）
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
        """先清屏去遮挡，再直接唤醒或启动本机已安装软件（支持未运行或缩在系统托盘的微信），置顶并居中放大。"""
        q = (app_query or "").strip()
        if not q:
            return {"ok": False, "error": "您想打开哪个软件呢？跟我说一下软件名字就行。"}

        # 1. 先检查目标软件是否已经在桌面上有可见窗口
        win = self._find_window(q)
        if clear_screen:
            self.clear_desktop(keep_hwnd=win["hwnd"] if win else None)

        launched_now = False
        if not win:
            target = self._resolve_app_executable(q)
            if not target:
                return {
                    "ok": False,
                    "error": f"我在电脑桌面、开始菜单和常用目录里都没找到“{q}”，您确认一下它是不是还没安装，或者名字略有不同？",
                }
            self._emit_progress(f"正在清屏并启动或唤醒《{q}》")
            try:
                os.startfile(target)
                launched_now = True
            except Exception as exc:
                try:
                    subprocess.Popen([target])
                    launched_now = True
                except Exception as exc2:
                    return {"ok": False, "error": f"启动《{q}》时失败了：{exc2 or exc}"}

            # 等待真实主窗口弹出（最多 6 秒，微信冷启动或从托盘唤醒通常 0.6~2.5 秒）
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                time.sleep(0.25)
                win = self._find_window(q)
                if win:
                    break

        if not win:
            return {
                "ok": True,
                "launched": launched_now,
                "summary": f"已经把《{q}》拉起来了，可能还在加载或者需要扫码登录，您稍等一两秒再让我帮您看界面就行。",
            }

        # 2. 找到真实窗口后，若仍需要放大则直接置顶聚焦并安全放大
        return self.focus_and_scale_window(
            app_query=q,
            scale_pct=scale_pct,
            clear_screen=False,  # 刚才已清过屏，避免重复最小化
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
        for hwnd, meta in list(self._scaled_windows.items()):
            try:
                self._undo_window_scale(meta)
            except Exception:
                pass

    @staticmethod
    def _capture_window_image(hwnd: int, crop_box: Tuple[int, int, int, int]) -> Optional[Image.Image]:
        """抓取目标窗口画面：优先 ImageGrab，若因 DWM/锁屏瞬态失败则自动降级为 PrintWindow(PW_RENDERFULLCONTENT)。"""
        try:
            return ImageGrab.grab(bbox=crop_box)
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
                    return None
                bmpinfo = bmp.GetInfo()
                bmpstr = bmp.GetBitmapBits(True)
                return Image.frombuffer(
                    "RGB",
                    (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                    bmpstr,
                    "raw",
                    "BGRX",
                    0,
                    1,
                )
            finally:
                win32gui.DeleteObject(bmp.GetHandle())
                save_dc.DeleteDC()
                mfc_dc.DeleteDC()
                win32gui.ReleaseDC(hwnd, hdc)
        except Exception:
            return None

    @staticmethod
    def _scroll_window_view(hwnd: int, l: int, t: int, r: int, b: int, dx: int = 0, dy: int = 0) -> None:
        """向目标窗口客户区发送柔和的多格滚轮事件（优先真实滚轮，并兼容向子渲染窗口直发 WM_MOUSEWHEEL/HWHEEL）。"""
        cx = max(l + 40, min(r - 40, int(l + (r - l) * 0.50)))
        cy = max(t + 100, min(b - 40, int(t + (b - t) * 0.55)))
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
        max_elements: int = 36,
        max_content_chars: int = 2400,
    ) -> Tuple[int, bool]:
        """扫描当前可视画面一屏，将新增去重后的正文块与元素追加进列表，返回 (新增条数, 是否调用了 OCR)。"""
        added = 0
        used_ocr = False
        cur_chars = sum(len(x) for x in content_blocks)

        # Layer 1: Windows UI Automation
        if not force_ocr:
            try:
                from pywinauto import Application
                app = Application(backend="uia").connect(handle=hwnd, timeout=2.2)
                dlg = app.window(handle=hwnd)
                action_types = {"Button", "Edit", "ListItem", "TabItem", "MenuItem", "Hyperlink", "CheckBox", "TreeItem", "ComboBox"}
                text_types = {"Text", "Document", "DataItem"}
                count = 0
                for ctrl in dlg.descendants():
                    count += 1
                    if count > 260 or (len(elements) >= max_elements and cur_chars >= max_content_chars):
                        break
                    try:
                        ctype = ctrl.element_info.control_type or ""
                        if ctype not in action_types and ctype not in text_types:
                            continue
                        raw_txt = strip_emoji((ctrl.window_text() or "").strip())
                        if not raw_txt or _is_chrome_noise(raw_txt):
                            continue
                        clean_txt = _URL_PATTERN.sub("", raw_txt).strip()
                        if not clean_txt:
                            continue

                        if ctype in text_types:
                            if len(clean_txt) >= 4 and clean_txt not in seen_blocks and cur_chars < max_content_chars:
                                seen_blocks.add(clean_txt)
                                snippet = clean_txt[:260]
                                content_blocks.append(snippet)
                                cur_chars += len(snippet)
                                added += 1
                            continue

                        if len(elements) >= max_elements or len(clean_txt) > 56 or clean_txt in seen_names:
                            continue
                        rect = ctrl.rectangle()
                        if rect.width() < 8 or rect.height() < 8:
                            continue
                        cx = (rect.left + rect.right) // 2
                        cy = (rect.top + rect.bottom) // 2
                        seen_names.add(clean_txt)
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
                    except Exception:
                        continue
            except Exception as exc:
                logger.debug("UIA 读取降级至 OCR: %s", exc)

        # Layer 2: 缺失处或强制视觉模式使用后台 2x 高清放大 + OCR 视觉补位
        if force_ocr or (len(elements) < 4 and len(content_blocks) < 2):
            used_ocr = True
            self._emit_progress(f"正在对《{title}》做高清画面文字补位识别")
            try:
                crop_box = (max(0, l), max(0, t), max(l + 50, r), max(t + 50, b))
                shot = self._capture_window_image(hwnd, crop_box)
                if shot is None:
                    raise RuntimeError("窗口画面抓取返回空")
                upscaled = shot.resize((shot.width * 2, shot.height * 2), Image.Resampling.BICUBIC)
                ocr_boxes = self.ocr.recognize(upscaled)
                for ob in ocr_boxes:
                    if len(elements) >= max_elements and cur_chars >= max_content_chars:
                        break
                    txt = _URL_PATTERN.sub("", strip_emoji(ob.text)).strip()
                    if not txt or _is_chrome_noise(txt):
                        continue
                    if len(txt) > 36:
                        if txt not in seen_blocks and cur_chars < max_content_chars:
                            seen_blocks.add(txt)
                            snippet = txt[:240]
                            content_blocks.append(snippet)
                            cur_chars += len(snippet)
                            added += 1
                        continue
                    if txt in seen_names or len(elements) >= max_elements:
                        continue
                    bl, bt, br, bb = ob.bbox
                    cx = crop_box[0] + int(((bl + br) / 2.0) / 2.0)
                    cy = crop_box[1] + int(((bt + bb) / 2.0) / 2.0)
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
    ) -> Dict[str, Any]:
        """双层控件与正文识别：放大后自动上下左右多屏巡航滑动读全全部内容，滤除外壳噪音与网址并复位。"""
        if app_query:
            res = self.focus_and_scale_window(app_query, scale_pct=int(self.cfg.get("desktop.scale_target_pct", 175)))
            if not res.get("ok"):
                return res
            hwnd = res["hwnd"]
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

        # 2. 若窗口已被放大或显式要求读全 -> 自动左右横滑 + 上下纵滑多屏巡航读全，再平稳回到起点
        is_scaled = hwnd in self._scaled_windows
        do_sweep = bool(sweep_scroll) if sweep_scroll is not None else is_scaled
        swept_views = 1
        had_horizontal_overflow = False
        had_vertical_overflow = False

        if do_sweep and (r - l) >= 240 and (b - t) >= 180:
            self._emit_progress(f"窗口已放大，正在上下左右轻滑《{title}》读全溢出内容")
            self._force_foreground(hwnd)
            # 步长控制在约 0.65~0.75 屏（4 格滚轮 = 480），确保相邻两屏有安全重叠、绝不跳过中间文字！
            h_step = 480
            v_step = 480

            # 2a. 先向右横滑探测右侧是否因放大而溢出（最多 3 步，画面未移动即停下并回左）
            right_steps = 0
            prev_thumb = self._window_thumb(hwnd, l, t, r, b)
            for _ in range(3):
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
            # 滑回最左侧（多补 1 步并稍作稳态停顿，确保彻底回到 x=0 原点再做纵向巡航）
            for _ in range(right_steps + 1):
                self._scroll_window_view(hwnd, l, t, r, b, dx=-h_step, dy=0)
                time.sleep(0.14)
            time.sleep(0.25)

            # 2b. 再向下纵滑读取下方内容（最多 4 步，通过缩略图精准判断是否真正滚到底；有横向溢出则顺带扫右侧）
            down_steps = 0
            prev_v_thumb = self._window_thumb(hwnd, l, t, r, b)
            for _ in range(4):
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
                    if had_horizontal_overflow:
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

            # 2c. 读完平滑滚回顶部原点，不把用户留在页面最底端
            for _ in range(down_steps + 2):
                self._scroll_window_view(hwnd, l, t, r, b, dx=0, dy=v_step)
                time.sleep(0.08)

        self._last_hwnd = hwnd
        self._last_app_title = title
        self._last_elements = elements

        # 动态组织简洁自然的自然语言摘要（不念外壳噪音、不硬限制 3 个）
        parts: List[str] = [f"当前看到的是《{title}》。"]
        if content_blocks:
            lead = " ".join(content_blocks[:3])[:140]
            parts.append(f"主要内容是：{lead}。")
        if elements:
            max_spoken = 6
            top_desc = "、".join(f"{e.index}号{e.name}" for e in elements[:max_spoken])
            more = f"，后面还有 {len(elements) - max_spoken} 项，需要随时叫我接着说" if len(elements) > max_spoken else ""
            parts.append(f"可以操作的选项有：{top_desc}{more}。")
        summary = "".join(parts)

        return {
            "ok": True,
            "title": title,
            "used_ocr": used_ocr,
            "swept_views": swept_views,
            "had_horizontal_overflow": had_horizontal_overflow,
            "had_vertical_overflow": had_vertical_overflow,
            "content_blocks": content_blocks,
            "elements": [asdict(e) for e in elements],
            "summary": summary,
        }

    def click_element(self, index: Optional[int] = None, text_query: str = "") -> Dict[str, Any]:
        """按编号或文字点击已识别的桌面元素，命中敏感动作自动触发双震拦截。"""
        target: Optional[DesktopElement] = None
        if index is not None:
            for e in self._last_elements:
                if e.index == index:
                    target = e
                    break
        elif text_query:
            q = text_query.strip().lower()
            for e in self._last_elements:
                if q in e.name.lower() or e.name.lower() in q:
                    target = e
                    break

        if not target:
            return {"ok": False, "error": "未找到对应的桌面编号元素，请先让我扫描当前窗口。"}

        if target.sensitive or any(sk in target.name for sk in self.cfg.sensitive_keywords):
            approved = self.confirm.request_confirmation(
                action_type="desktop_sensitive_click",
                summary=f"即将在《{self._last_app_title}》中点击敏感按钮“{target.name}”",
                details={"window": self._last_app_title, "target": target.name},
                pan=(target.x_ratio - 0.5) * 1.2,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": f"已取消点击“{target.name}”。"}

        if self._last_hwnd and win32gui.IsWindow(self._last_hwnd):
            self._force_foreground(self._last_hwnd)
            time.sleep(0.1)

        pyautogui.click(target.center_x, target.center_y)
        time.sleep(0.25)
        return {
            "ok": True,
            "clicked": asdict(target),
            "x_ratio": target.x_ratio,
            "summary": f"已在《{self._last_app_title}》点击 {target.index}号“{target.name}”。",
        }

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
