"""事件总线、五节点反馈状态定义与全链路零 Emoji 净化工具。"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List


# 严格过滤彩色系统 Emoji 与变异选择符，确保 UI 与语音播报洁净无乱码
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE0E-\U0000FE0F"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)


def strip_emoji(text: str) -> str:
    if not text:
        return ""
    cleaned = _EMOJI_RE.sub("", str(text))
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


_SENSITIVE_INPUT_RE = re.compile(
    r"(密码|口令|验证码|通行证|pwd|password|passcode|pin码)\s*(?:是|为|叫|:|：)?\s*([^\s，。！？,!?]{2,32})",
    re.IGNORECASE,
)


def redact_sensitive_text(text: str) -> str:
    """对日志/UI 流中的密码与口令做脱敏打码，严禁明文落盘。"""
    if not text:
        return ""
    s = str(text)
    s = _SENSITIVE_INPUT_RE.sub(lambda m: f"{m.group(1)} ***", s)
    return s


class FeedbackNode(str, Enum):
    """对应总体方案第四章五大即时反馈节点。"""
    IDLE = "idle"
    NODE_01_LISTEN = "node_01_listen"        # 01 收声即回响（轻震 + 轻提示音）
    NODE_02_WAITING = "node_02_waiting"      # 02 等待不黑箱（呼吸慢震 + 阶段播报）
    NODE_03_INTERRUPT = "node_03_interrupt"  # 03 随叫随停（毫秒打断 + 短震）
    NODE_04_CONFIRM = "node_04_confirm"      # 04 敏感动作双震拦截（挂起 + 有力双震）
    NODE_05_VERIFY = "node_05_verify"        # 05 结果核验与异常即报（清脆单震 / 长震）


@dataclass
class AppEvent:
    kind: str
    payload: Dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)


class EventBus:
    """线程安全的轻量发布订阅总线，连接后端状态机与可选演示浮条。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: List[Callable[[AppEvent], None]] = []

    def subscribe(self, fn: Callable[[AppEvent], None]) -> None:
        with self._lock:
            if fn not in self._subscribers:
                self._subscribers.append(fn)

    def unsubscribe(self, fn: Callable[[AppEvent], None]) -> None:
        with self._lock:
            if fn in self._subscribers:
                self._subscribers.remove(fn)

    def emit(self, kind: str, **payload: Any) -> None:
        sanitized: Dict[str, Any] = {}
        for k, v in payload.items():
            sanitized[k] = strip_emoji(v) if isinstance(v, str) else v
        ev = AppEvent(kind=kind, payload=sanitized)
        with self._lock:
            subs = list(self._subscribers)
        for fn in subs:
            try:
                fn(ev)
            except Exception:
                pass
