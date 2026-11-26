"""Windows 底层低延迟全局键盘钩子 (WH_KEYBOARD_LL)。

默认采用方案 B（纯盲操 0 延迟接管）：
- 按住 Space：0ms 立即拦截（绝不向当前焦点窗口打出一串空格），启动收声轻震与录音；松手即发。
- Ctrl + Alt + S：一键暂停 / 恢复空格监听（方便随时正常打字）。
- Esc：播报中/执行中/敏感待确认时，立即拦截并毫秒级打断或拒绝；空闲态 450ms 内连按两下触发快照撤回。
- Enter：仅在敏感操作双震拦截挂起时生效确认放行，其余时间 100% 正常透传。
- Alt + Up/Down：切段重听（模拟交互棒侧面滚轮）。
- Ctrl + Up/Down：调节语速（模拟交互棒侧面滚轮）。
- Ctrl + Shift + H：一键隐私打码脱敏截图求助。
- Ctrl + Alt + H：显示 / 隐藏演示监控浮条。

同时兼容方案 A（配置 input.mode: "a"，短按空格正常打字、长按 >=250ms 说话）。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger("shengban.hotkey")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_QUIT = 0x0012

LLKHF_INJECTED = 0x10

VK_SPACE = 0x20
VK_RETURN = 0x0D
VK_ESCAPE = 0x1B
VK_UP = 0x26
VK_DOWN = 0x28
VK_CONTROL = 0x11
VK_MENU = 0x12     # Alt
VK_SHIFT = 0x10
VK_S = 0x53
VK_H = 0x48

KEYEVENTF_KEYUP = 0x0002

LRESULT = ctypes.c_ssize_t


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL


def _key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def _inject_space_tap() -> None:
    """方案 A 短按空格回补注入（带 LLKHF_INJECTED 标志不会被钩子二次拦截）。"""
    user32.keybd_event(VK_SPACE, 0, 0, 0)
    user32.keybd_event(VK_SPACE, 0, KEYEVENTF_KEYUP, 0)


@dataclass
class HotkeyCallbacks:
    on_ptt_start: Callable[[], None]
    on_ptt_end: Callable[[], None]
    on_interrupt: Callable[[], None]
    on_undo_snapshot: Callable[[], None]
    on_confirm_accept: Callable[[], None]
    on_toggle_pause: Callable[[bool], None]
    on_segment_nav: Callable[[int], None]
    on_rate_change: Callable[[int], None]
    on_privacy_help: Callable[[], None]
    on_toggle_hud: Callable[[], None]
    # 状态查询回调（保持钩子回调零阻塞！）
    is_confirm_pending: Callable[[], bool]
    is_busy_or_speaking: Callable[[], bool]


class GlobalHotkeyListener:
    """独立消息泵线程运行的全局钩子监听器。"""

    def __init__(
        self,
        callbacks: HotkeyCallbacks,
        mode: str = "b",
        long_press_ms: int = 250,
        double_esc_window_ms: int = 450,
        enabled_on_start: bool = True,
    ) -> None:
        self.cb = callbacks
        self.mode = mode.lower()
        self.long_press_sec = long_press_ms / 1000.0
        self.double_esc_window = double_esc_window_ms / 1000.0
        self.enabled = enabled_on_start

        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._hook_id: Optional[int] = None
        self._hook_proc_ref = None
        self._running = False

        # 状态标志
        self._space_held = False
        self._ptt_active = False
        self._mode_a_timer: Optional[threading.Timer] = None
        self._last_idle_esc_ts: float = 0.0

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, name="shengban-kbd-hook", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread_id:
            user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)

    def set_enabled(self, flag: bool) -> None:
        self.enabled = flag
        if not flag and self._ptt_active:
            self._ptt_active = False
            self._space_held = False
            self._dispatch(self.cb.on_ptt_end)

    @staticmethod
    def _dispatch(fn: Callable, *args) -> None:
        """Windows 低级键盘钩子回调必须在极短时间内返回，所有业务逻辑异步派发！"""
        threading.Thread(target=fn, args=args, daemon=True).start()

    def _run_loop(self) -> None:
        self._thread_id = kernel32.GetCurrentThreadId()
        self._hook_proc_ref = HOOKPROC(self._low_level_proc)
        self._hook_id = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc_ref, None, 0)
        if not self._hook_id:
            logger.error("全局键盘钩子安装失败，错误码=%s", ctypes.GetLastError())
            return

        logger.info("全局按键监听已激活（模式=%s，空格盲操接管=%s）", self.mode.upper(), self.enabled)
        msg = wintypes.MSG()
        while self._running and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if self._hook_id:
            user32.UnhookWindowsHookEx(self._hook_id)
            self._hook_id = None

    def _low_level_proc(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            # 跳过自动化或本程序自身注入的按键事件，防自激死循环
            if not (kb.flags & LLKHF_INJECTED):
                vk = kb.vkCode
                is_down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                is_up = wParam in (WM_KEYUP, WM_SYSKEYUP)

                ctrl = _key_down(VK_CONTROL)
                alt = _key_down(VK_MENU)
                shift = _key_down(VK_SHIFT)

                # 1. Ctrl + Alt + S：暂停 / 恢复空格盲操监听
                if is_down and ctrl and alt and not shift and vk == VK_S:
                    self.enabled = not self.enabled
                    if not self.enabled and self._ptt_active:
                        self._ptt_active = False
                        self._space_held = False
                        self._dispatch(self.cb.on_ptt_end)
                    self._dispatch(self.cb.on_toggle_pause, self.enabled)
                    return 1

                # 2. Ctrl + Alt + H：显示 / 隐藏演示监控浮条
                if is_down and ctrl and alt and not shift and vk == VK_H:
                    self._dispatch(self.cb.on_toggle_hud)
                    return 1

                # 3. Ctrl + Shift + H：一键隐私打码脱敏截图求助
                if is_down and ctrl and shift and not alt and vk == VK_H:
                    self._dispatch(self.cb.on_privacy_help)
                    return 1

                # 4. Alt + Up / Down：切段重听（侧面滚轮替代）
                if is_down and alt and not ctrl and vk in (VK_UP, VK_DOWN):
                    self._dispatch(self.cb.on_segment_nav, -1 if vk == VK_UP else 1)
                    return 1

                # 5. Ctrl + Up / Down：语速调节
                if is_down and ctrl and not alt and not shift and vk in (VK_UP, VK_DOWN):
                    self._dispatch(self.cb.on_rate_change, 8 if vk == VK_UP else -8)
                    return 1

                # 6. Enter：仅在敏感操作双震挂起时接管确认放行
                if is_down and vk == VK_RETURN and self.cb.is_confirm_pending():
                    self._dispatch(self.cb.on_confirm_accept)
                    return 1

                # 7. Esc：播报/运行/待确认时毫秒打断；空闲连按两下触发快照撤回
                if is_down and vk == VK_ESCAPE:
                    if self.cb.is_confirm_pending() or self.cb.is_busy_or_speaking():
                        self._last_idle_esc_ts = 0.0
                        self._dispatch(self.cb.on_interrupt)
                        return 1
                    now = time.monotonic()
                    if now - self._last_idle_esc_ts <= self.double_esc_window:
                        self._last_idle_esc_ts = 0.0
                        self._dispatch(self.cb.on_undo_snapshot)
                        return 1
                    self._last_idle_esc_ts = now

                # 8. Spacebar 按住说话 (PTT)
                if self.enabled and vk == VK_SPACE and not ctrl and not alt:
                    if is_down:
                        if self.mode == "b":
                            if not self._space_held:
                                self._space_held = True
                                self._ptt_active = True
                                self._dispatch(self.cb.on_ptt_start)
                            return 1  # 吞掉首次及所有按住连发
                        else:
                            # 模式 A：短按回补空格，长按进入说话
                            if not self._space_held:
                                self._space_held = True
                                self._ptt_active = False
                                self._mode_a_timer = threading.Timer(self.long_press_sec, self._mode_a_trigger)
                                self._mode_a_timer.daemon = True
                                self._mode_a_timer.start()
                            return 1
                    elif is_up and self._space_held:
                        self._space_held = False
                        if self._mode_a_timer is not None:
                            self._mode_a_timer.cancel()
                            self._mode_a_timer = None
                        if self._ptt_active:
                            self._ptt_active = False
                            self._dispatch(self.cb.on_ptt_end)
                        elif self.mode == "a":
                            self._dispatch(_inject_space_tap)
                        return 1

        return user32.CallNextHookEx(self._hook_id, nCode, wParam, lParam)

    def _mode_a_trigger(self) -> None:
        if self._space_held and not self._ptt_active:
            self._ptt_active = True
            self._dispatch(self.cb.on_ptt_start)
