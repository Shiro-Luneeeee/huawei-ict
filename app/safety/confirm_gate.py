"""敏感动作双震硬拦截网关（本地代码强约束，AI 模型无法绕过）。

命中付款、结算、删除文件、覆盖写入文档、清空表单或对外发送消息时：
1. 挂起当前工具执行线程 / CodeArts CLI MCP 调用；
2. 触发 04 号节点【有力双震】并清晰逐项朗读对象、金额或文件名；
3. 等待用户按 Enter（或语音“确认”）放行，按 Esc 或超时安全取消。
"""
from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from app.events import EventBus, FeedbackNode, strip_emoji

logger = logging.getLogger("shengban.safety.confirm")


@dataclass
class PendingConfirmation:
    req_id: str
    action_type: str
    summary: str
    details: Dict[str, Any] = field(default_factory=dict)
    pan: float = 0.0
    event: threading.Event = field(default_factory=threading.Event)
    approved: Optional[bool] = None
    warning_played: bool = False


class ConfirmGate:
    def __init__(
        self,
        event_bus: EventBus,
        on_trigger_feedback: Callable[[str, float], bool],
        timeout_sec: float = 45.0,
    ) -> None:
        self.bus = event_bus
        self.on_trigger_feedback = on_trigger_feedback
        self.timeout_sec = float(timeout_sec)

        self._lock = threading.Lock()
        self._pending: Optional[PendingConfirmation] = None

    @property
    def is_pending(self) -> bool:
        with self._lock:
            return self._pending is not None

    def current_summary(self) -> str:
        with self._lock:
            return self._pending.summary if self._pending else ""

    def request_confirmation(
        self,
        action_type: str,
        summary: str,
        details: Optional[Dict[str, Any]] = None,
        pan: float = 0.0,
    ) -> bool:
        clean_summary = strip_emoji(summary).strip()
        req = PendingConfirmation(
            req_id=uuid.uuid4().hex[:8],
            action_type=strip_emoji(action_type),
            summary=clean_summary,
            details=details or {},
            pan=pan,
        )

        with self._lock:
            # 若存在旧挂起单，先安全拒绝释放
            if self._pending is not None:
                self._pending.approved = False
                self._pending.event.set()
            self._pending = req

        logger.info("触发敏感动作双震拦截 [%s]: %s", req.action_type, req.summary)
        self.bus.emit(
            "node_change",
            node=FeedbackNode.NODE_04_CONFIRM.value,
            label="敏感动作双震拦截",
            detail=clean_summary,
        )
        self.bus.emit(
            "confirm_request",
            req_id=req.req_id,
            action_type=req.action_type,
            summary=clean_summary,
            details=req.details,
        )

        # 先播放警告，播报完成后才开始接受确认和计时。
        warning_played = False
        try:
            warning_played = self.on_trigger_feedback(clean_summary, pan)
        except Exception as exc:
            logger.error("敏感拦截声震播报回调异常: %s", exc)

        with self._lock:
            if self._pending is req and warning_played and not req.event.is_set():
                req.warning_played = True
            elif not req.event.is_set():
                req.approved = False
                req.event.set()

        signaled = req.event.wait(timeout=self.timeout_sec)

        with self._lock:
            if self._pending is req:
                self._pending = None

        approved = bool(signaled and req.approved is True)
        self.bus.emit(
            "confirm_resolved",
            req_id=req.req_id,
            approved=approved,
            reason="approved" if approved else ("timeout" if not signaled else "rejected"),
        )
        logger.info("敏感拦截结果 [%s]: approved=%s (signaled=%s)", req.req_id, approved, signaled)
        return approved

    def resolve(self, approved: bool) -> bool:
        with self._lock:
            req = self._pending
            if req is None or req.event.is_set() or (approved and not req.warning_played):
                return False
            req.approved = approved
            req.event.set()
            return True
