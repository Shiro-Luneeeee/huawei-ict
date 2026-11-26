"""纯系统协议层：Windows 通知中心 (wpndatabase.db) 免开窗消息读取、收件箱融合与结构化 IM/邮件外发。"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from pypinyin import lazy_pinyin

from app.config import AppConfig, resolve_path
from app.events import strip_emoji
from app.safety.confirm_gate import ConfirmGate

logger = logging.getLogger("shengban.actuators.comm")

_CHANNEL_MAP = (
    (("weixin", "wechat", "micromessage"), "微信"),
    (("tencent.qq", "qq.exe", "tim.exe", "!qq"), "QQ"),
    (("feishu", "lark"), "飞书"),
    (("dingtalk", "ding"), "钉钉"),
    (("outlook", "mail", "thunderbird", "foxmail"), "邮箱"),
    (("telegram",), "Telegram"),
    (("applemusic",), "苹果音乐"),
)


def _friendly_app_name(primary_id: str) -> str:
    low = (primary_id or "").lower()
    for keys, label in _CHANNEL_MAP:
        if any(k in low for k in keys):
            return label
    cleaned = re_sub_pkg(primary_id)
    return cleaned or "系统通知"


def re_sub_pkg(primary_id: str) -> str:
    raw = (primary_id or "").strip()
    if "!" in raw:
        raw = raw.split("!")[-1]
    if "_" in raw and "." in raw:
        raw = raw.split("_")[0].split(".")[-1]
    elif "." in raw:
        raw = raw.split(".")[-1]
    return strip_emoji(raw)[:24]


def _filetime_to_str(arrival_val: Any) -> tuple[float, str]:
    try:
        raw = int(arrival_val or 0)
        if raw > 10_000_000_000_000_000:
            unix_ts = (raw / 10_000_000.0) - 11_644_473_600.0
        elif raw > 1_000_000_000_000:
            unix_ts = raw / 1000.0
        else:
            unix_ts = float(raw)
        if unix_ts <= 0:
            return 0.0, ""
        return unix_ts, datetime.fromtimestamp(unix_ts).strftime("%m月%d日 %H:%M")
    except Exception:
        return 0.0, ""


def _parse_toast_xml(payload_val: Any) -> tuple[str, str]:
    if payload_val is None:
        return "", ""
    if isinstance(payload_val, (bytes, bytearray)):
        text = payload_val.decode("utf-8", errors="replace")
    else:
        text = str(payload_val)
    text = text.strip()
    if not text.startswith("<"):
        clean = strip_emoji(text)
        return "", clean[:180]
    try:
        root = ET.fromstring(text)
        texts = [
            strip_emoji("".join(el.itertext())).strip()
            for el in root.findall(".//text")
        ]
        texts = [t for t in texts if t]
        if not texts:
            return "", ""
        if len(texts) == 1:
            return texts[0], ""
        return texts[0], " ".join(texts[1:])
    except Exception:
        return "", strip_emoji(text)[:180]


def _full_pinyin(text: str) -> str:
    chars = [c for c in (text or "").strip() if "\u4e00" <= c <= "\u9fff" or c.isalnum()]
    if not chars:
        return ""
    return "".join(lazy_pinyin("".join(chars), errors="default")).lower()


class NotificationAndCommService:
    """免触碰微信/QQ 界面：读取 Windows 通知中心新消息，外加飞书/钉钉 Webhook 与安全双震外发。"""

    def __init__(self, cfg: AppConfig, confirm_gate: Optional[ConfirmGate] = None) -> None:
        self.cfg = cfg
        self.confirm = confirm_gate
        self.inbox_file: Path = resolve_path("data/comm_inbox.json")
        self.outbox_file: Path = resolve_path("data/comm_outbox.json")
        self.inbox_file.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _default_wpn_db_path() -> Path:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local_app) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"

    def _read_wpndatabase_toasts(self, max_rows: int = 80) -> tuple[List[Dict[str, Any]], bool]:
        db_path = self._default_wpn_db_path()
        if not db_path.exists():
            return [], False

        uid = uuid.uuid4().hex[:8]
        tmp_base = Path(tempfile.gettempdir()) / f"shengban_wpn_{uid}.db"
        copied_files: List[Path] = []
        items: List[Dict[str, Any]] = []
        try:
            shutil.copy2(db_path, tmp_base)
            copied_files.append(tmp_base)
            for suf in ("-wal", "-shm"):
                side = Path(str(db_path) + suf)
                if side.exists():
                    dst = Path(str(tmp_base) + suf)
                    shutil.copy2(side, dst)
                    copied_files.append(dst)

            conn = sqlite3.connect(str(tmp_base), timeout=2.0)
            try:
                rows = conn.execute(
                    """
                    SELECT h.PrimaryId, n.Payload, n.ArrivalTime
                    FROM Notification n
                    JOIN NotificationHandler h ON n.HandlerId = h.RecordId
                    WHERE lower(COALESCE(n.Type, '')) = 'toast'
                    ORDER BY n.ArrivalTime DESC
                    LIMIT ?
                    """,
                    (int(max_rows),),
                ).fetchall()
            finally:
                conn.close()

            for primary_id, payload, arrival_time in rows:
                app_name = _friendly_app_name(str(primary_id or ""))
                title, body = _parse_toast_xml(payload)
                if not title and not body:
                    continue
                unix_ts, time_label = _filetime_to_str(arrival_time)
                sender = title or app_name
                content = body or title
                items.append(
                    {
                        "app": app_name,
                        "handler_id": str(primary_id or ""),
                        "sender": sender,
                        "content": content[:260],
                        "unix_ts": unix_ts,
                        "time_label": time_label,
                        "source": "windows_toast",
                    }
                )
            return items, True
        except Exception as exc:
            logger.debug("读取 wpndatabase.db 降级: %s", exc)
            return [], False
        finally:
            for f in copied_files:
                try:
                    f.unlink(missing_ok=True)
                except Exception:
                    pass

    def _read_local_inbox(self) -> List[Dict[str, Any]]:
        if not self.inbox_file.exists():
            return []
        try:
            data = json.loads(self.inbox_file.read_text(encoding="utf-8"))
            if not isinstance(data, list):
                return []
            out = []
            for it in data:
                if not isinstance(it, dict):
                    continue
                out.append(
                    {
                        "app": strip_emoji(str(it.get("app") or "消息")),
                        "handler_id": str(it.get("handler_id") or "local_inbox"),
                        "sender": strip_emoji(str(it.get("sender") or "")).strip(),
                        "content": strip_emoji(str(it.get("content") or "")).strip(),
                        "unix_ts": float(it.get("unix_ts") or time.time()),
                        "time_label": str(it.get("time_label") or time.strftime("%m月%d日 %H:%M")),
                        "source": str(it.get("source") or "local_inbox"),
                    }
                )
            return out
        except Exception:
            return []

    def add_inbox_item(self, app: str, sender: str, content: str, time_label: str = "") -> None:
        existing = self._read_local_inbox()
        existing.insert(
            0,
            {
                "app": strip_emoji(app),
                "sender": strip_emoji(sender),
                "content": strip_emoji(content),
                "unix_ts": time.time(),
                "time_label": time_label or time.strftime("%m月%d日 %H:%M"),
                "source": "local_inbox",
            },
        )
        self.inbox_file.write_text(json.dumps(existing[:50], ensure_ascii=False, indent=2), encoding="utf-8")

    def list_notifications(
        self,
        app_filter: str = "",
        sender_filter: str = "",
        limit: int = 10,
    ) -> Dict[str, Any]:
        """从 Windows 系统通知库与本地消息盒读取最新通知，支持精确匹配与同音发件人候选消歧。"""
        toast_items, wpn_ok = self._read_wpndatabase_toasts(max_rows=100)
        inbox_items = self._read_local_inbox()
        all_items = inbox_items + toast_items
        all_items.sort(key=lambda x: float(x.get("unix_ts") or 0.0), reverse=True)

        af = strip_emoji(app_filter or "").strip().lower()
        if af:
            alias = {"wechat": "微信", "weixin": "微信", "lark": "飞书"}.get(af, af)
            filtered_app = [
                it for it in all_items
                if alias in it["app"].lower() or af in it["handler_id"].lower() or af in it["app"].lower()
            ]
        else:
            filtered_app = all_items

        sf = strip_emoji(sender_filter or "").strip()
        if sf:
            sfl = sf.lower()
            exact_hits = [
                it for it in filtered_app
                if sfl in it["sender"].lower() or sfl in it["content"].lower()
            ]
            if exact_hits:
                shown = exact_hits[: max(1, int(limit))]
                latest = shown[0]
                if len(shown) == 1:
                    t_note = f"（{latest['time_label']}）" if latest["time_label"] else ""
                    summary_msg = f"刚帮你看了一眼，{latest['app']}里 {latest['sender']} 给你发了条消息，说的是：“{latest['content']}”{t_note}。"
                else:
                    summary_msg = (
                        f"刚帮你看过和“{sf}”相关的消息啦，最近一共 {len(shown)} 条，最新一条在 {latest['app']} 里说的是："
                        f"“{latest['content'][:70]}”。前面还有 {len(shown) - 1} 条，要不要我挨条细念给你听？"
                    )
                return {
                    "ok": True,
                    "found": True,
                    "count": len(shown),
                    "can_read_detail": len(shown) > 1,
                    "notifications": shown,
                    "verified_evidence": {"wpndatabase_accessible": wpn_ok, "matched_count": len(shown), "sender": sf},
                    "summary": summary_msg,
                }

            # 精确未命中 -> 按同音拼音寻找潜在发件人，但绝不盲目当成同一人直接张冠李戴！
            target_py = _full_pinyin(sf)
            senders = []
            seen_s = set()
            homophone_senders: List[str] = []
            for it in filtered_app:
                s = it["sender"]
                if not s or s in seen_s:
                    continue
                seen_s.add(s)
                senders.append(s)
                if target_py and _full_pinyin(s) == target_py:
                    homophone_senders.append(s)

            cand_list = homophone_senders or senders[:5]
            if homophone_senders:
                return {
                    "ok": True,
                    "found": False,
                    "need_confirm_name": True,
                    "ambiguous_candidates": homophone_senders,
                    "notifications": [],
                    "verified_evidence": {"wpndatabase_accessible": wpn_ok, "homophone_candidates": homophone_senders},
                    "summary": (
                        f"系统通知里没看到直接叫“{sf}”的消息，不过同音的倒是有“{'、'.join(homophone_senders)}”，"
                        f"是这位吗？如果不是的话，麻烦拆字告诉我“{sf}”是哪几个字呀。"
                    ),
                }
            if cand_list:
                return {
                    "ok": True,
                    "found": False,
                    "need_confirm_name": True,
                    "ambiguous_candidates": cand_list,
                    "notifications": [],
                    "verified_evidence": {"wpndatabase_accessible": wpn_ok, "recent_senders": cand_list},
                    "summary": (
                        f"最近的通知消息里没有看到“{sf}”发来的记录，目前收到的联系人主要有：{'、'.join(cand_list)}。"
                        f"你想听其中谁的消息，或者把“{sf}”的写法跟我再对一下？"
                    ),
                }
            return {
                "ok": True,
                "found": False,
                "notifications": [],
                "verified_evidence": {"wpndatabase_accessible": wpn_ok, "total": len(filtered_app)},
                "summary": f"暂时还没收到来自{app_filter or '常用聊天软件'}的新通知，没看到“{sf}”的消息记录。",
            }

        # 无指定发件人，先用人话总结最新大意，再问要不要细念
        top = filtered_app[: max(1, int(limit))]
        if not top:
            target_desc = f"来自{app_filter}的" if app_filter else "任何"
            return {
                "ok": True,
                "found": True,
                "count": 0,
                "notifications": [],
                "verified_evidence": {"wpndatabase_accessible": wpn_ok, "count": 0},
                "summary": f"帮你看了一眼，暂时还没有收到{target_desc}新消息。",
            }

        latest = top[0]
        if len(top) == 1:
            msg_summary = f"刚帮你看了一眼，最新收到一条 {latest['app']} 的消息，{latest['sender']} 说：“{latest['content'][:70]}”。"
        else:
            apps = "、".join(dict.fromkeys(it["app"] for it in top[:4] if it.get("app")))
            msg_summary = (
                f"刚帮你翻了一下最近的通知，一共看到 {len(top)} 条，主要是{apps}发来的。"
                f"最新一条是 {latest['app']} 里 {latest['sender']} 说：“{latest['content'][:65]}”。"
                f"要不要我把最近这几条挨个细念给你听？"
            )
        return {
            "ok": True,
            "found": True,
            "count": len(top),
            "can_read_detail": len(top) > 1,
            "notifications": top,
            "verified_evidence": {"wpndatabase_accessible": wpn_ok, "count": len(top)},
            "summary": msg_summary,
        }

    def send_structured_message(
        self,
        channel: str,
        recipient: str,
        message_text: str,
    ) -> Dict[str, Any]:
        """结构化发消息（双震确认硬拦截 -> 飞书/钉钉 Webhook 实发或结构化发件队列留存）。"""
        ch = strip_emoji(channel or "feishu").strip().lower()
        rec = strip_emoji(recipient or "").strip()
        msg = strip_emoji(message_text or "").strip()
        if not rec:
            return {"ok": False, "need_slot": "recipient", "error": "你还没告诉我要发给谁呢。"}
        if not msg:
            return {"ok": False, "need_slot": "message_text", "error": f"准备给“{rec}”发什么内容呀？告诉我我先念给你核对。"}

        ch_label = {"feishu": "飞书", "lark": "飞书", "dingtalk": "钉钉", "email": "邮箱", "wechat": "微信"}.get(ch, ch or "工作消息")

        # 敏感动作强制经过双震确认网关！
        if self.confirm is not None:
            approved = self.confirm.request_confirmation(
                action_type="comm_send_message",
                summary=f"即将通过{ch_label}给“{rec}”发送消息：{msg}",
                details={"channel": ch_label, "recipient": rec, "message_text": msg},
                pan=0.0,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": f"已经取消给“{rec}”发这条消息，什么都没发出去。"}

        delivery_mode = "structured_outbox"
        webhook_url = ""
        if ch in ("feishu", "lark"):
            webhook_url = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
        elif ch in ("dingtalk", "ding"):
            webhook_url = os.environ.get("DINGTALK_WEBHOOK_URL", "").strip()

        if webhook_url:
            try:
                payload = {"msg_type": "text", "content": {"text": f"@{rec} {msg}"}}
                with httpx.Client(timeout=5.0, trust_env=False) as client:
                    resp = client.post(webhook_url, json=payload)
                    resp.raise_for_status()
                delivery_mode = f"{ch}_webhook"
            except Exception as exc:
                return {"ok": False, "error": f"往{ch_label}发送时网络没通：{exc}"}

        # 写入本地结构化发件记录并核验落盘
        existing: List[Dict[str, Any]] = []
        if self.outbox_file.exists():
            try:
                existing = json.loads(self.outbox_file.read_text(encoding="utf-8"))
                if not isinstance(existing, list):
                    existing = []
            except Exception:
                existing = []

        record = {
            "id": uuid.uuid4().hex[:8],
            "channel": ch_label,
            "recipient": rec,
            "message_text": msg,
            "delivery_mode": delivery_mode,
            "sent_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        existing.insert(0, record)
        self.outbox_file.write_text(json.dumps(existing[:50], ensure_ascii=False, indent=2), encoding="utf-8")

        note = (
            f"已经确认发给{ch_label}的“{rec}”啦！"
            if webhook_url
            else f"已经确认把给“{rec}”的消息登记进{ch_label}发件队列里存好啦。"
        )
        if ch == "wechat" and not webhook_url:
            note = (
                f"我已经把你想跟“{rec}”说的话记录下来了；因为个人版微信不开放外部直发通道，"
                f"需要真正对外直发的话建议改走飞书、钉钉或者邮件。"
            )
        return {
            "ok": True,
            "record": record,
            "verified_evidence": {"outbox_file": str(self.outbox_file), "delivery_mode": delivery_mode, "id": record["id"]},
            "summary": note,
        }
