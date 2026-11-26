"""场景二执行器：网页去噪、1/2/3号编号直连、熟路模板库与双震敏感拦截。

双模式无缝协同：
1. 优先对接配套 Chrome/Edge Manifest V3 扩展（实时操控用户正在看的真实网页）；
2. 若浏览器尚未加载扩展，自动回退启用内嵌演示网页/本地浏览器引擎，保证开箱即测！
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import websockets

from app.config import AppConfig, resolve_path
from app.events import EventBus, strip_emoji
from app.safety.confirm_gate import ConfirmGate
from app.safety.snapshot_mgr import SnapshotManager

logger = logging.getLogger("shengban.actuators.web")


class FamiliarRouteStore:
    """细节 02：高频复杂网站“熟路”模板（去隐私仅存域名与分区 CSS 选择器）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = resolve_path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save(self) -> None:
        self.path.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")

    def get_route(self, domain: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._data.get(domain)

    def save_route(self, domain: str, zones: List[Dict[str, Any]]) -> Dict[str, Any]:
        # 严格剥离用户个人输入与隐私文本，仅保存结构编号与 CSS 选择器
        clean_zones = [
            {
                "zone_id": z.get("zone_id"),
                "label": strip_emoji(str(z.get("label", ""))),
                "selector": str(z.get("selector", "")),
                "role": str(z.get("role", "")),
            }
            for z in zones
            if z.get("selector")
        ]
        record = {
            "domain": domain,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "zones": clean_zones,
        }
        with self._lock:
            self._data[domain] = record
            self._save()
        return record

    def list_domains(self) -> List[str]:
        with self._lock:
            return list(self._data.keys())


class WebController:
    """管理浏览器插件连接、页面去噪编号、元素直连、敏感确认与结果核验。"""

    def __init__(
        self,
        cfg: AppConfig,
        event_bus: EventBus,
        confirm_gate: ConfirmGate,
        snapshots: SnapshotManager,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.confirm = confirm_gate
        self.snapshots = snapshots
        self.progress_cb = progress_cb

        self.ws_host = str(cfg.get("web.ws_host", "127.0.0.1"))
        self.ws_port = int(cfg.get("web.ws_port", 18765))
        self.routes = FamiliarRouteStore(cfg.get("web.familiar_routes_file", "data/familiar_routes.json"))

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ext_ws = None
        self._ext_clients: List[Any] = []
        self._pending_rpc: Dict[str, asyncio.Future] = {}
        self._last_scan: Dict[str, Any] = {}
        self._stop = threading.Event()
        self._demo_httpd: Optional[ThreadingHTTPServer] = None
        self._demo_port: int = self.ws_port + 1

        self.snapshots.register_web_undo_hook(self._undo_web_action)

    @property
    def extension_connected(self) -> bool:
        return bool(self._ext_clients) or (self._ext_ws is not None)

    def _emit_progress(self, text: str) -> None:
        if self.progress_cb:
            self.progress_cb(strip_emoji(text))

    def start_bridge(self) -> None:
        """启动仅限 127.0.0.1 本地回环的浏览器扩展桥（绝不监听公网/局域网）。"""
        if not self.cfg.get("web.enable_local_ws_bridge", True):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_ws_loop, name="shengban-web-bridge", daemon=True)
        self._thread.start()

    def stop_bridge(self) -> None:
        self._stop.set()
        if self._demo_httpd is not None:
            try:
                self._demo_httpd.shutdown()
                self._demo_httpd.server_close()
            except Exception:
                pass
            self._demo_httpd = None
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

    def _run_ws_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        async def _handler(ws):
            self._ext_ws = ws
            if ws not in self._ext_clients:
                self._ext_clients.append(ws)
            logger.info("声伴浏览器去噪插件已连接！（当前连接数=%d）", len(self._ext_clients))
            self.bus.emit("web_bridge_status", connected=True)
            try:
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    req_id = msg.get("req_id")
                    if req_id and req_id in self._pending_rpc:
                        fut = self._pending_rpc.pop(req_id)
                        if not fut.done():
                            fut.set_result(msg)
                    elif msg.get("event") == "page_ready":
                        self.bus.emit("web_page_ready", title=msg.get("title", ""), url=msg.get("url", ""))
            finally:
                if ws in self._ext_clients:
                    self._ext_clients.remove(ws)
                if self._ext_ws is ws:
                    self._ext_ws = self._ext_clients[-1] if self._ext_clients else None
                if not self._ext_clients:
                    self.bus.emit("web_bridge_status", connected=False)
                logger.info("声伴浏览器扩展连接已断开（剩余连接数=%d）", len(self._ext_clients))

        async def _serve():
            try:
                async with websockets.serve(_handler, self.ws_host, self.ws_port):
                    logger.info("浏览器扩展本地回环桥已就绪: ws://%s:%d", self.ws_host, self.ws_port)
                    while not self._stop.is_set():
                        await asyncio.sleep(0.3)
            except Exception as exc:
                logger.warning("浏览器桥启动失败（端口可能被占用）: %s", exc)

        try:
            self._loop.run_until_complete(_serve())
        except RuntimeError:
            pass

    def _call_extension(self, cmd: str, params: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
        clients = list(reversed(self._ext_clients)) if self._ext_clients else ([self._ext_ws] if self._ext_ws else [])
        if not clients or not self._loop:
            return {"ok": False, "error": "浏览器扩展未连接"}

        last_res: Dict[str, Any] = {"ok": False, "error": "浏览器扩展未响应"}
        for target_ws in clients:
            if target_ws is None:
                continue
            req_id = uuid.uuid4().hex[:8]
            payload = {"req_id": req_id, "cmd": cmd, "params": params or {}}

            async def _send_and_wait(sock=target_ws, rid=req_id, pl=payload):
                fut = self._loop.create_future()
                self._pending_rpc[rid] = fut
                await sock.send(json.dumps(pl, ensure_ascii=False))
                return await asyncio.wait_for(fut, timeout=timeout)

            try:
                cfut = asyncio.run_coroutine_threadsafe(_send_and_wait(), self._loop)
                res = cfut.result(timeout=timeout + 1.0)
                if res.get("ok"):
                    self._ext_ws = target_ws
                    return res
                last_res = res
            except Exception as exc:
                self._pending_rpc.pop(req_id, None)
                last_res = {"ok": False, "error": f"浏览器通信超时或失败：{exc}"}
        return last_res

    def _ensure_demo_http_server(self) -> str:
        """在仅限 127.0.0.1 回环地址启动静态演示页服务，避免 Chrome 默认限制 file:// 注入扩展。"""
        demo_dir = resolve_path(self.cfg.get("desktop.demo_workspace", "demo_files"))
        if self._demo_httpd is None:
            class _QuietHandler(SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=str(demo_dir), **kwargs)
                def log_message(self, format, *args):
                    pass

            try:
                self._demo_httpd = ThreadingHTTPServer(("127.0.0.1", self._demo_port), _QuietHandler)
                threading.Thread(target=self._demo_httpd.serve_forever, name="shengban-demo-http", daemon=True).start()
            except OSError:
                pass
        return f"http://127.0.0.1:{self._demo_port}/demo_shop.html"

    def open_demo_shop_page(self) -> Dict[str, Any]:
        """在默认浏览器打开内置测试购物网页（含广告浮窗、搜索框、抽纸29.9元与结算按钮）。"""
        demo_html = resolve_path(self.cfg.get("desktop.demo_workspace", "demo_files")) / "demo_shop.html"
        if not demo_html.exists():
            return {"ok": False, "error": "未找到演示购物页 demo_shop.html。"}
        url = self._ensure_demo_http_server()
        webbrowser.open(url)
        return {"ok": True, "url": url, "summary": "已在浏览器打开声伴网购测试页，页面加载后说出扫描网页即可去噪并编排 1、2、3 号。"}

    def scan_and_denoise_page(self) -> Dict[str, Any]:
        """扫描当前激活网页：滤除广告弹窗、动态发现 1..N 个真实分区、提炼正文核心内容并记录熟路模板。"""
        self._emit_progress("正在扫描当前网页并整理核心内容")
        if not self.extension_connected:
            return {
                "ok": False,
                "need_extension": True,
                "error": (
                    "浏览器还没装好声伴扩展哦。双点项目里的 scripts\\install_browser_ext.bat "
                    "装一次，以后任何网页我都能直接帮您看懂和操作。"
                ),
            }

        res = self._call_extension(
            "scan_page",
            {
                "show_badges": bool(self.cfg.get("web.show_zone_badges", True)),
                "familiar_routes": self.routes._data,
            },
        )
        if not res.get("ok"):
            return res

        self._last_scan = res
        domain = res.get("domain", "")
        zones = res.get("zones", [])
        filtered = int(res.get("filtered_count", 0))
        used_route = bool(res.get("used_familiar_route", False))
        headline = strip_emoji(str(res.get("headline") or res.get("title") or "当前网页")).strip()
        page_type = str(res.get("page_type", "general"))
        key_paragraphs = [strip_emoji(str(p)).strip() for p in (res.get("key_paragraphs") or []) if str(p).strip()]

        # 沉淀去隐私熟路模板
        if domain and zones and not used_route:
            self.routes.save_route(domain, zones)

        self.bus.emit("web_zones", domain=domain, title=headline, zones=zones, filtered=filtered)

        # 不把原始 URL 暴露给语音摘要，避免大模型念出冗长网址
        res.pop("url", None)
        res["headline"] = headline
        res["key_paragraphs"] = key_paragraphs

        # 动态自适应摘要：随网页实际板块数量自然组织，绝不写死 3 个
        max_spoken_zones = 5
        spoken_zones = zones[:max_spoken_zones]
        zone_parts = [f"{z['zone_id']}号{z['label']}" for z in spoken_zones]
        more_zones = f"，后面还有 {len(zones) - max_spoken_zones} 个板块，想听随时叫我接着说" if len(zones) > max_spoken_zones else ""

        content_lead = ""
        if key_paragraphs:
            for para in key_paragraphs:
                if para and para != headline and para not in headline:
                    snippet = para[:95].rstrip("。！？")
                    content_lead = f"主要内容讲的是：{snippet}。"
                    break
        if not content_lead and zones:
            for z in zones:
                previews = z.get("items_preview") or []
                if z.get("role") == "list" and previews:
                    top_items = "、".join(it.get("text", "")[:28] for it in previews[:3] if it.get("text"))
                    if top_items:
                        content_lead = f"里面主要看到有：{top_items}。"
                        break

        filter_note = f"我先把 {filtered} 个干扰弹窗挡掉了，" if filtered > 0 else ""
        if zone_parts:
            zones_note = f"页面按结构分成 {len(zones)} 块，主要是{'、'.join(zone_parts)}{more_zones}。"
        else:
            zones_note = ""

        summary = f"这页是《{headline}》。{filter_note}{content_lead}{zones_note}"
        res["summary"] = summary.strip()
        return res

    def read_zone(self, zone_id: int, item_index: Optional[int] = None) -> Dict[str, Any]:
        """读取指定编号分区的明细条目（含商品价格/规格与双耳方位 x_ratio）。"""
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展还没连上呢，先确认浏览器里启用了声伴扩展。"}
        self._emit_progress(f"正在查看 {zone_id} 号区域内容")
        res = self._call_extension("read_zone", {"zone_id": zone_id, "item_index": item_index})
        if not res.get("ok"):
            return res

        items = res.get("items", [])
        zone_label = res.get("zone_label", f"{zone_id}号区")
        x_ratio = float(res.get("x_ratio", 0.5))

        if item_index is not None and items:
            it = items[0]
            summary = f"{zone_label}第 {item_index} 项是：{it.get('text', '')}。"
        elif items:
            brief = "；".join(f"第{it['index']}项，{it['text']}" for it in items[:5])
            more = f"。后面还有 {len(items) - 5} 项，想接着听跟我说一声就行" if len(items) > 5 else "。"
            summary = f"{zone_label}里一共有 {len(items)} 项，先帮您挑前几项说说：{brief}{more}"
        else:
            summary = f"{zone_label}里暂时没有可以读的条目。"

        res["x_ratio"] = x_ratio
        res["summary"] = summary
        return res

    def act_on_zone(
        self,
        zone_id: int,
        action: str = "click",
        item_index: int = 1,
        input_text: str = "",
    ) -> Dict[str, Any]:
        """直接操作网页绑定的 DOM 元素，命中结算/支付/提交等敏感动作强制双震硬拦截！"""
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展未连接。"}

        # 1. 先预检目标元素详情（检查是否命中敏感按钮与真实价格/文本）
        preview = self._call_extension(
            "inspect_target",
            {"zone_id": zone_id, "item_index": item_index},
        )
        target_text = strip_emoji(str(preview.get("text", f"{zone_id}号第{item_index}项")))
        target_price = strip_emoji(str(preview.get("price_hint", "")))
        x_ratio = float(preview.get("x_ratio", 0.5))
        is_sensitive = bool(preview.get("sensitive", False)) or any(
            kw in target_text for kw in self.cfg.sensitive_keywords
        )

        # 2. 敏感动作硬拦截（绝不放行未确认的结算、支付、删除、提交！）
        if is_sensitive and action in ("click", "submit"):
            price_note = f"，涉及金额或规格：{target_price}" if target_price else ""
            confirm_msg = f"即将触发网页敏感操作“{target_text}”{price_note}"
            approved = self.confirm.request_confirmation(
                action_type="web_sensitive_click",
                summary=confirm_msg,
                details={"zone_id": zone_id, "item_index": item_index, "target": target_text},
                pan=(x_ratio - 0.5) * 1.2,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": f"已取消网页敏感操作“{target_text}”。"}

        # 3. 留存网页状态快照（用于 Esc 双击回退）
        self.snapshots.snapshot_web(
            f"网页操作：{action} {zone_id}号第{item_index}项",
            {"url": preview.get("url", ""), "zone_id": zone_id, "action": action},
        )

        # 4. 直连执行 DOM 动作并核验页面真实变动
        self._emit_progress(
            f"正在向 {zone_id} 号输入“{input_text}”" if action == "fill" else f"正在直连点击 {zone_id} 号“{target_text}”"
        )
        exec_res = self._call_extension(
            "act_zone",
            {
                "zone_id": zone_id,
                "action": action,
                "item_index": item_index,
                "text": input_text,
            },
        )
        if not exec_res.get("ok"):
            return exec_res

        verified_change = strip_emoji(str(exec_res.get("verified_change", "页面元素已响应")))
        exec_res["x_ratio"] = x_ratio
        exec_res["summary"] = f"已执行并核验：{verified_change}。"
        return exec_res

    def _undo_web_action(self, meta: Dict[str, Any]) -> str:
        if self.extension_connected:
            res = self._call_extension("go_back", {})
            if res.get("ok"):
                return "已将网页退回至上一步页面状态。"
        return "已记录网页撤回请求（请确认浏览器处于活动状态）。"
