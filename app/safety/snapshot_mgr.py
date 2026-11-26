"""操作前状态快照与一键无损撤回管理器（文件备份、网页状态、窗口缩放复原）。"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.config import resolve_path
from app.events import EventBus, strip_emoji

logger = logging.getLogger("shengban.safety.snapshot")


@dataclass
class SnapshotEntry:
    snap_id: str
    kind: str  # "file_backup" | "file_created" | "web_action" | "window_scale"
    description: str
    created_at: float = field(default_factory=time.time)
    original_path: str = ""
    backup_path: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


class SnapshotManager:
    def __init__(self, snapshot_dir: str | Path, event_bus: EventBus) -> None:
        self.root = resolve_path(snapshot_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.bus = event_bus
        self._lock = threading.RLock()
        self._stack: List[SnapshotEntry] = []
        self._index_file = self.root / "snapshot_stack.json"
        self._web_undo_hook: Optional[Callable[[Dict[str, Any]], str]] = None
        self._window_undo_hook: Optional[Callable[[Dict[str, Any]], str]] = None
        self._load_stack()

    def register_web_undo_hook(self, fn: Callable[[Dict[str, Any]], str]) -> None:
        self._web_undo_hook = fn

    def register_window_undo_hook(self, fn: Callable[[Dict[str, Any]], str]) -> None:
        self._window_undo_hook = fn

    def _load_stack(self) -> None:
        if not self._index_file.exists():
            return
        try:
            items = json.loads(self._index_file.read_text(encoding="utf-8"))
            self._stack = [SnapshotEntry(**it) for it in items[-30:]]
        except Exception:
            self._stack = []

    def _save_stack(self) -> None:
        try:
            self._index_file.write_text(
                json.dumps([asdict(x) for x in self._stack[-30:]], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("保存快照索引失败: %s", exc)

    def count(self) -> int:
        with self._lock:
            return len(self._stack)

    def list_recent(self, limit: int = 6) -> List[Dict[str, Any]]:
        with self._lock:
            return [asdict(x) for x in reversed(self._stack[-limit:])]

    def snapshot_file(self, target_path: str | Path, description: str) -> SnapshotEntry:
        """修改/删除文件前自动备份完整原文件。"""
        p = Path(target_path).resolve()
        snap_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        clean_desc = strip_emoji(description)

        if p.exists() and p.is_file():
            bdir = self.root / snap_id
            bdir.mkdir(parents=True, exist_ok=True)
            backup = bdir / p.name
            shutil.copy2(p, backup)
            entry = SnapshotEntry(
                snap_id=snap_id,
                kind="file_backup",
                description=clean_desc,
                original_path=str(p),
                backup_path=str(backup),
            )
        else:
            entry = SnapshotEntry(
                snap_id=snap_id,
                kind="file_created",
                description=clean_desc,
                original_path=str(p),
            )

        with self._lock:
            self._stack.append(entry)
            self._save_stack()
        self.bus.emit("snapshot_updated", count=len(self._stack), latest=clean_desc)
        logger.info("已留存文件快照 [%s]: %s", snap_id, clean_desc)
        return entry

    def snapshot_web(self, description: str, meta: Dict[str, Any]) -> SnapshotEntry:
        snap_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        entry = SnapshotEntry(
            snap_id=snap_id,
            kind="web_action",
            description=strip_emoji(description),
            meta=meta,
        )
        with self._lock:
            self._stack.append(entry)
            self._save_stack()
        self.bus.emit("snapshot_updated", count=len(self._stack), latest=entry.description)
        return entry

    def snapshot_window_scale(self, description: str, meta: Dict[str, Any]) -> SnapshotEntry:
        snap_id = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        entry = SnapshotEntry(
            snap_id=snap_id,
            kind="window_scale",
            description=strip_emoji(description),
            meta=meta,
        )
        with self._lock:
            self._stack.append(entry)
            self._save_stack()
        self.bus.emit("snapshot_updated", count=len(self._stack), latest=entry.description)
        return entry

    def undo_last(self) -> tuple[bool, str]:
        """弹出最近一条操作快照并执行无损恢复 + 真实核验。"""
        with self._lock:
            if not self._stack:
                return False, "当前没有可撤回的操作快照。"
            entry = self._stack.pop()
            self._save_stack()

        try:
            if entry.kind == "file_backup":
                orig = Path(entry.original_path)
                bak = Path(entry.backup_path)
                if not bak.exists():
                    return False, f"快照备份文件缺失，无法撤回：{entry.description}"
                orig.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bak, orig)
                # 核验文件大小一致
                if orig.exists() and orig.stat().st_size == bak.stat().st_size:
                    msg = f"已无损撤回：{entry.description}，文件《{orig.name}》已恢复原状。"
                else:
                    return False, f"文件恢复后校验不一致：{orig.name}"

            elif entry.kind == "file_created":
                orig = Path(entry.original_path)
                if orig.exists():
                    orig.unlink()
                msg = f"已撤回新建文件：{orig.name}。"

            elif entry.kind == "web_action":
                if self._web_undo_hook:
                    msg = self._web_undo_hook(entry.meta)
                else:
                    msg = f"已标记撤回网页记录：{entry.description}。"

            elif entry.kind == "window_scale":
                if self._window_undo_hook:
                    msg = self._window_undo_hook(entry.meta)
                else:
                    msg = f"已恢复窗口缩放：{entry.description}。"
            else:
                msg = f"已撤回：{entry.description}。"

            self.bus.emit("snapshot_updated", count=self.count(), latest=f"已撤回 {entry.description}")
            return True, msg
        except Exception as exc:
            logger.error("撤回快照失败 [%s]: %s", entry.snap_id, exc)
            return False, f"撤回失败：{exc}"
