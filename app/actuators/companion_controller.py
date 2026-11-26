"""主动副驾控制器：本地语音备忘录与定时提醒、听觉雷达后台盯梢（下载/网页关键词）以及专属自然语言连招宏。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.config import AppConfig, resolve_path
from app.events import EventBus, strip_emoji

logger = logging.getLogger("shengban.actuators.companion")


def _parse_due_timestamp(time_expr: str) -> Optional[float]:
    """将常见中文口语时间表达式（如“10秒后”、“20分钟后”、“2小时后”、“明天上午10点”、“18:30”）解析为 Unix 时间戳。"""
    s = (time_expr or "").strip()
    if not s:
        return None
    now = datetime.now()

    # 相对时长：X 秒/分钟/小时 后
    m_sec = re.search(r"(\d+)\s*秒", s)
    if m_sec:
        return time.time() + int(m_sec.group(1))
    m_min = re.search(r"(\d+)\s*(?:分钟|分)", s)
    if m_min and "点" not in s and ":" not in s:
        return time.time() + int(m_min.group(1)) * 60
    m_hr = re.search(r"(\d+)\s*(?:小时|钟头)", s)
    if m_hr:
        extra_m = re.search(r"(\d+)\s*(?:分钟|分)", s)
        mins = int(extra_m.group(1)) if extra_m else 0
        return time.time() + int(m_hr.group(1)) * 3600 + mins * 60

    # 绝对时刻：今天/明天/后天 + 几点几分 或 HH:MM
    day_offset = 0
    if "后天" in s:
        day_offset = 2
    elif "明天" in s:
        day_offset = 1

    m_hm = re.search(r"(\d{1,2})\s*[:：点时]\s*(\d{1,2})?", s)
    if m_hm:
        hr = int(m_hm.group(1))
        mn = int(m_hm.group(2)) if m_hm.group(2) else (30 if "半" in s else 0)
        if any(k in s for k in ("下午", "晚上", "傍晚")) and hr < 12:
            hr += 12
        target = (now + timedelta(days=day_offset)).replace(hour=min(23, hr), minute=min(59, mn), second=0, microsecond=0)
        if target.timestamp() <= time.time() and day_offset == 0:
            target += timedelta(days=1)
        return target.timestamp()
    return None


class CompanionController:
    """整合语音备忘/定时提醒、听觉雷达后台盯梢（下载完成/网页关键词出现）与专属连招宏。"""

    def __init__(
        self,
        cfg: AppConfig,
        event_bus: EventBus,
        on_proactive_alert: Callable[[str], None],
        web_ctrl: Any = None,
    ) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.on_alert = on_proactive_alert
        self.web = web_ctrl

        self.notes_file: Path = resolve_path("data/notes.json")
        self.macros_file: Path = resolve_path("data/macros.json")
        self.notes_file.parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._notes: List[Dict[str, Any]] = self._load_json(self.notes_file, [])
        self._macros: Dict[str, str] = self._load_json(self.macros_file, {})

        # 听觉雷达盯梢任务（纯内存，重启自动清空防骚扰）
        self._watches: List[Dict[str, Any]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _save_notes(self) -> None:
        self.notes_file.write_text(json.dumps(self._notes, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_macros(self) -> None:
        self.macros_file.write_text(json.dumps(self._macros, ensure_ascii=False, indent=2), encoding="utf-8")

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._daemon_loop, name="shengban-companion", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # 1. 语音备忘录与定时提醒
    # ------------------------------------------------------------------
    def manage_reminders(
        self,
        action: str = "list",
        content: str = "",
        time_expr: str = "",
        keyword: str = "",
    ) -> Dict[str, Any]:
        act = (action or "list").strip().lower()
        if act in ("add", "create", "set"):
            clean = strip_emoji(content or "").strip()
            if not clean:
                return {"ok": False, "error": "还没告诉我您要记什么内容呢。"}
            due_ts = _parse_due_timestamp(time_expr)
            item = {
                "id": uuid.uuid4().hex[:8],
                "content": clean,
                "created_at": time.strftime("%Y-%m-%d %H:%M"),
                "due_ts": due_ts,
                "due_label": time.strftime("%m月%d日 %H:%M", time.localtime(due_ts)) if due_ts else "",
                "fired": False,
            }
            with self._lock:
                self._notes.insert(0, item)
                self._save_notes()
            if due_ts:
                return {
                    "ok": True,
                    "item": item,
                    "summary": f"好嘞，已经定好提醒了，到了 {item['due_label']} 我会轻声叫您：{clean}。",
                }
            return {
                "ok": True,
                "item": item,
                "summary": f"已经帮您记进备忘录啦：{clean}。随时想查问我一声就行。",
            }

        if act in ("delete", "remove", "clear_done"):
            kw = strip_emoji(keyword or content or "").strip().lower()
            with self._lock:
                before = len(self._notes)
                if kw:
                    self._notes = [n for n in self._notes if kw not in n["content"].lower()]
                else:
                    self._notes = [n for n in self._notes if not n.get("fired")]
                removed = before - len(self._notes)
                self._save_notes()
            return {"ok": True, "removed": removed, "summary": f"已经清理掉 {removed} 条备忘提醒了。"}

        # 默认 list / search
        kw = strip_emoji(keyword or content or "").strip().lower()
        with self._lock:
            items = [
                n for n in self._notes
                if (not kw or kw in n["content"].lower()) and not n.get("fired")
            ]
        if not items:
            return {"ok": True, "items": [], "summary": "目前没有未完成的备忘或定时提醒。"}
        parts = []
        for idx, it in enumerate(items[:5], 1):
            t_note = f"（{it['due_label']}提醒）" if it.get("due_label") else ""
            parts.append(f"第{idx}条，{it['content']}{t_note}")
        more = f"，后面还有 {len(items) - 5} 条" if len(items) > 5 else ""
        return {
            "ok": True,
            "items": items[:15],
            "summary": f"您这边记了 {len(items)} 条备忘提醒：{'；'.join(parts)}{more}。",
        }

    # ------------------------------------------------------------------
    # 2. 听觉雷达后台盯梢（盯下载完成 / 盯网页关键词出现）
    # ------------------------------------------------------------------
    def manage_watch(
        self,
        action: str = "list",
        watch_type: str = "downloads",
        keyword: str = "",
        interval_sec: int = 20,
    ) -> Dict[str, Any]:
        act = (action or "list").strip().lower()
        if act in ("add", "start"):
            wtype = (watch_type or "downloads").strip().lower()
            wid = uuid.uuid4().hex[:8]
            if wtype in ("download", "downloads"):
                dl_dir = Path.home() / "Downloads"
                existing = {p.name for p in dl_dir.iterdir() if p.is_file()} if dl_dir.exists() else set()
                task = {
                    "id": wid,
                    "type": "downloads",
                    "keyword": strip_emoji(keyword or "").strip().lower(),
                    "interval": max(5, min(120, int(interval_sec or 10))),
                    "last_check": 0.0,
                    "known_files": existing,
                }
                with self._lock:
                    self._watches.append(task)
                return {
                    "ok": True,
                    "watch_id": wid,
                    "summary": "好，我已经在后台帮您盯着下载目录了，一旦文件下完我会立刻轻声叫您。",
                }

            if wtype in ("web", "web_keyword", "page"):
                kw = strip_emoji(keyword or "").strip()
                if not kw:
                    return {"ok": False, "error": "请告诉我您想在网页里盯哪几个关键词，比如“有票”或“可报名”。"}
                task = {
                    "id": wid,
                    "type": "web_keyword",
                    "keyword": kw,
                    "interval": max(15, min(300, int(interval_sec or 30))),
                    "last_check": time.time(),
                }
                with self._lock:
                    self._watches.append(task)
                return {
                    "ok": True,
                    "watch_id": wid,
                    "summary": f"已经开启听觉雷达盯梢啦，每 {task['interval']} 秒悄悄看一眼当前网页，只要出现“{kw}”我马上提醒您。",
                }

            return {"ok": False, "error": f"暂不支持的盯梢类型：{watch_type}"}

        if act in ("stop", "clear", "cancel"):
            with self._lock:
                cnt = len(self._watches)
                self._watches.clear()
            return {"ok": True, "summary": f"已经关闭了全部 {cnt} 项后台盯梢任务。"}

        with self._lock:
            active = [{"id": w["id"], "type": w["type"], "keyword": w.get("keyword", "")} for w in self._watches]
        if not active:
            return {"ok": True, "watches": [], "summary": "目前后台没有在运行的盯梢任务。"}
        desc = "、".join(
            f"盯下载" if w["type"] == "downloads" else f"盯网页关键词“{w['keyword']}”" for w in active
        )
        return {"ok": True, "watches": active, "summary": f"后台正在帮您盯着 {len(active)} 件事：{desc}。"}

    # ------------------------------------------------------------------
    # 3. 自然语言「专属连招（语音宏）」
    # ------------------------------------------------------------------
    def manage_macros(self, action: str = "list", name: str = "", instructions: str = "") -> Dict[str, Any]:
        act = (action or "list").strip().lower()
        clean_name = strip_emoji(name or "").strip()
        if act in ("save", "add", "set"):
            clean_inst = strip_emoji(instructions or "").strip()
            if not clean_name or not clean_inst:
                return {"ok": False, "error": "保存连招需要告诉我触发口令（比如“下班放松”）和具体要办的步骤。"}
            with self._lock:
                self._macros[clean_name] = clean_inst
                self._save_macros()
            return {
                "ok": True,
                "name": clean_name,
                "instructions": clean_inst,
                "summary": f"记住啦！以后您只要跟我说“{clean_name}”，我就自动帮您办：{clean_inst}。",
            }

        if act in ("delete", "remove"):
            with self._lock:
                existed = self._macros.pop(clean_name, None) is not None
                self._save_macros()
            return {
                "ok": existed,
                "summary": f"已经把专属连招“{clean_name}”删掉了。" if existed else f"没找到叫“{clean_name}”的连招。",
            }

        with self._lock:
            items = dict(self._macros)
        if not items:
            return {"ok": True, "macros": {}, "summary": "您还没有保存过专属连招，随时可以说“以后我说下班放松，你就帮我……”来教我。"}
        desc = "；".join(f"“{k}”：{v[:40]}" for k, v in list(items.items())[:6])
        return {"ok": True, "macros": items, "summary": f"您一共存了 {len(items)} 个专属连招：{desc}。"}

    def match_macro(self, utterance: str) -> Optional[Tuple[str, str]]:
        """检查用户口语是否精准命中某条已存的专属连招。"""
        u = strip_emoji(utterance or "").strip().strip("。！？!? ")
        if not u or len(u) > 20:
            return None
        with self._lock:
            for name, inst in self._macros.items():
                if u == name or (len(name) >= 3 and name in u and not any(k in u for k in ("记住", "以后我说", "删除连招", "删掉连招"))):
                    return name, inst
        return None

    # ------------------------------------------------------------------
    # 后台低耗守护循环（每 3 秒检查到点提醒与听觉雷达）
    # ------------------------------------------------------------------
    def _daemon_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            # 1. 检查到点定时提醒
            fired_msgs: List[str] = []
            with self._lock:
                dirty = False
                for item in self._notes:
                    due = item.get("due_ts")
                    if due and not item.get("fired") and now >= float(due):
                        item["fired"] = True
                        fired_msgs.append(item["content"])
                        dirty = True
                if dirty:
                    self._save_notes()
            for msg in fired_msgs:
                try:
                    self.on_alert(f"提醒一下哦，时间到了：{msg}。")
                except Exception as exc:
                    logger.debug("播报提醒异常: %s", exc)

            # 2. 检查听觉雷达盯梢任务
            self._tick_watches(now)
            time.sleep(3.0)

    def _tick_watches(self, now: float) -> None:
        with self._lock:
            tasks = list(self._watches)
        completed_ids: List[str] = []

        for task in tasks:
            if now - float(task.get("last_check", 0.0)) < float(task.get("interval", 15)):
                continue
            task["last_check"] = now

            if task["type"] == "downloads":
                dl_dir = Path.home() / "Downloads"
                if not dl_dir.exists():
                    continue
                known: set = task["known_files"]
                kw = task.get("keyword", "")
                for p in dl_dir.iterdir():
                    if not p.is_file():
                        continue
                    # 忽略尚未下载完成的临时后缀
                    if p.suffix.lower() in (".crdownload", ".part", ".tmp", ".download"):
                        continue
                    if p.name not in known:
                        known.add(p.name)
                        if not kw or kw in p.name.lower():
                            completed_ids.append(task["id"])
                            self.on_alert(f"告诉您一声，文件《{p.name}》已经下载完成啦。")
                            break

            elif task["type"] == "web_keyword" and self.web and self.web.extension_connected:
                try:
                    res = self.web._call_extension("scan_page", {"show_badges": False, "sweep_scroll": False}, timeout=5.0)
                    if res.get("ok"):
                        blob = " ".join([str(res.get("headline", "")), *(res.get("key_paragraphs") or [])])
                        if task["keyword"].lower() in blob.lower():
                            completed_ids.append(task["id"])
                            self.on_alert(f"盯梢有动静啦！当前网页里已经出现了您要找的“{task['keyword']}”。")
                except Exception:
                    pass

        if completed_ids:
            with self._lock:
                self._watches = [w for w in self._watches if w["id"] not in completed_ids]
