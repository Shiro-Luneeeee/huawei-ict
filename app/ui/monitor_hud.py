"""可选极简演示状态浮条（基于本机已装 pywebview，可随时隐藏/呼出）。"""
from __future__ import annotations

import ctypes
import json
import logging
import threading
from pathlib import Path
from typing import Optional

from app.core import ShengbanCore
from app.events import AppEvent

logger = logging.getLogger("shengban.ui.hud")

HUD_WIDTH = 800
HUD_COMPACT_HEIGHT = 216
HUD_EXPANDED_HEIGHT = 482


class _HudJsApi:
    def __init__(self, core: ShengbanCore, hud: "MonitorHUD") -> None:
        self.core = core
        self.hud = hud

    def toggle_pause(self, _=None) -> None:
        new_state = not self.core.hotkeys.enabled
        self.core.hotkeys.set_enabled(new_state)
        self.core.on_toggle_pause(new_state)

    def hide_hud(self, _=None) -> None:
        self.hud.hide()

    def resize_hud(self, expanded: bool) -> None:
        self.hud.set_expanded(bool(expanded))

    def get_speech_rate(self) -> dict[str, int]:
        tts = self.core.tts
        return {"rate_pct": tts.rate_pct, "min": tts.MIN_RATE_PCT, "max": tts.MAX_RATE_PCT}

    def set_speech_rate(self, rate_pct: int) -> int:
        return self.core.tts.set_rate(int(rate_pct))

    def demo_haptics(self, _=None) -> None:
        self.core.demo_haptic_showcase()

    def undo_snapshot(self, _=None) -> None:
        threading.Thread(target=self.core.on_undo_snapshot, daemon=True).start()

    def privacy_help(self, _=None) -> None:
        self.core.on_privacy_help()

    def interrupt(self, _=None) -> None:
        threading.Thread(target=self.core.on_interrupt, daemon=True).start()

    def confirm_accept(self, _=None) -> None:
        threading.Thread(target=self.core.on_confirm_accept, daemon=True).start()

    def submit_text(self, text: str) -> None:
        threading.Thread(target=self.core.submit_text_command, args=(str(text),), daemon=True).start()


class MonitorHUD:
    """底部置顶便携器物状态浮条，平时可按 Ctrl+Alt+H 隐藏进入纯盲操。"""

    def __init__(self, core: ShengbanCore) -> None:
        self.core = core
        self._window = None
        self._visible = True
        self._expanded = True
        self._ready = False
        self._pending_events: list[dict] = []
        self._lock = threading.Lock()
        self.core.register_hud_toggle(self.toggle)
        self.core.bus.subscribe(self._on_event)

    def _on_event(self, ev: AppEvent) -> None:
        data = {"kind": ev.kind, "payload": ev.payload}
        if not self._ready or self._window is None:
            with self._lock:
                self._pending_events.append(data)
                if len(self._pending_events) > 30:
                    self._pending_events.pop(0)
            return
        self._push_js(data)

    def _push_js(self, data: dict) -> None:
        if self._window is None:
            return
        try:
            js = f"window.__shengbanPush && window.__shengbanPush({json.dumps(data, ensure_ascii=False)});"
            self._window.evaluate_js(js)
        except Exception:
            pass

    def toggle(self) -> None:
        if self._window is None:
            return
        if self._visible:
            self.hide()
        else:
            self.show()

    def hide(self) -> None:
        self._visible = False
        if self._window is not None:
            try:
                self._window.hide()
            except Exception:
                pass

    def show(self) -> None:
        self._visible = True
        if self._window is not None:
            try:
                self._window.show()
            except Exception:
                pass

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        if self._window is None:
            return
        h = HUD_EXPANDED_HEIGHT if expanded else HUD_COMPACT_HEIGHT
        try:
            sw = ctypes.windll.user32.GetSystemMetrics(0)
            sh = ctypes.windll.user32.GetSystemMetrics(1)
            x = max(20, (sw - HUD_WIDTH) // 2)
            y = max(30, sh - h - 56)
            self._window.resize(HUD_WIDTH, h)
            self._window.move(x, y)
        except Exception:
            pass

    def run_blocking(self) -> None:
        """在主线程运行 pywebview 事件循环（Windows GUI 要求主线程）。"""
        import webview

        html_path = Path(__file__).resolve().parent / "hud.html"
        sw = ctypes.windll.user32.GetSystemMetrics(0)
        sh = ctypes.windll.user32.GetSystemMetrics(1)
        initial_height = HUD_EXPANDED_HEIGHT
        x = max(0, (sw - HUD_WIDTH) // 2)
        y = max(0, (sh - initial_height) // 2)

        api = _HudJsApi(self.core, self)
        self._window = webview.create_window(
            title="声伴 · 声震监控台",
            url=html_path.as_uri(),
            width=HUD_WIDTH,
            height=initial_height,
            x=x,
            y=y,
            resizable=True,
            frameless=False,
            easy_drag=False,
            on_top=True,
            background_color="#F7F7F5",
            js_api=api,
        )

        def _on_loaded():
            self._ready = True
            logger.info("桌面窗口内容已加载")
            with self._lock:
                queued = list(self._pending_events)
                self._pending_events.clear()
            for item in queued:
                self._push_js(item)

        self._window.events.loaded += _on_loaded
        logger.info("正在显示桌面窗口: %s x %s at (%s, %s)", HUD_WIDTH, initial_height, x, y)
        webview.start(debug=False)
