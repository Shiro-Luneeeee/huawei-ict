"""场景二执行器：网页去噪、1/2/3号编号直连、熟路模板库与双震敏感拦截。

双模式无缝协同：
1. 优先对接配套 Chrome/Edge Manifest V3 扩展（实时操控用户正在看的真实网页）；
2. 若浏览器尚未加载扩展，自动回退启用内嵌演示网页/本地浏览器引擎，保证开箱即测！
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import websockets

from app.config import AppConfig, resolve_path
from app.events import EventBus, strip_emoji
from app.safety.confirm_gate import ConfirmGate
from app.safety.snapshot_mgr import SnapshotManager

logger = logging.getLogger("shengban.actuators.web")


def find_chrome_exe() -> Optional[str]:
    """显式定位本机 Google Chrome 可执行文件，彻底杜绝 webbrowser.open() 误唤 Edge。"""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return str(Path(cand).resolve())
    return shutil.which("chrome") or shutil.which("chrome.exe")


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
        self._remaining_paragraphs: List[str] = []
        self._last_headline: str = ""
        self._last_read_ts: float = 0.0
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
        if self._thread and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=1.2)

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

    def _launch_chrome(self, url: str, new_window: bool = False) -> bool:
        """强制拉起 Google Chrome 并打开目标网址（绝不落入系统默认 Edge）。"""
        chrome_exe = find_chrome_exe()
        if not chrome_exe:
            return False
        cmd = [chrome_exe]
        if new_window:
            cmd.append("--new-window")
        cmd.append(url)
        try:
            subprocess.Popen(cmd)
            return True
        except Exception as exc:
            logger.warning("启动谷歌浏览器失败: %s", exc)
            return False

    def _bring_chrome_foreground(self) -> None:
        try:
            import win32con
            import win32gui
            def _cb(hwnd, out):
                if win32gui.IsWindowVisible(hwnd):
                    t = (win32gui.GetWindowText(hwnd) or "").lower()
                    if "chrome" in t or "google" in t:
                        out.append(hwnd)
                return True
            hits: List[int] = []
            win32gui.EnumWindows(_cb, hits)
            if hits:
                h = hits[0]
                if win32gui.IsIconic(h):
                    win32gui.ShowWindow(h, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(h)
        except Exception:
            pass

    def open_demo_shop_page(self) -> Dict[str, Any]:
        """在谷歌浏览器打开内置测试购物网页（含广告浮窗、搜索框、抽纸29.9元与结算按钮）。"""
        demo_html = resolve_path(self.cfg.get("desktop.demo_workspace", "demo_files")) / "demo_shop.html"
        if not demo_html.exists():
            return {"ok": False, "error": "未找到演示购物页 demo_shop.html。"}
        url = self._ensure_demo_http_server()
        return self.navigate(url, new_tab=True)

    def navigate(self, url_or_query: str, new_tab: bool = False) -> Dict[str, Any]:
        """用 Google Chrome 直达指定网站或站内搜索页（Chrome 后台无窗口时自动建窗并连上扩展扫页）。"""
        raw = strip_emoji(url_or_query or "").strip()
        if not raw:
            return {"ok": False, "error": "还没告诉我你要打开哪个网站或者搜什么内容呢。"}

        target_url = self._resolve_url_or_search(raw)
        self._emit_progress("正在谷歌浏览器里打开这个网页")

        if self.extension_connected:
            res = self._call_extension("navigate_url", {"url": target_url, "new_tab": new_tab}, timeout=12.0)
            if res.get("ok"):
                self._bring_chrome_foreground()
                scan = res.get("scan")
                if isinstance(scan, dict) and scan.get("ok"):
                    self._last_scan = scan
                    headline = strip_emoji(str(scan.get("headline") or res.get("title") or "目标网页")).strip()
                    key_paras = [strip_emoji(str(p)).strip() for p in (scan.get("key_paragraphs") or []) if str(p).strip()]
                    zones = scan.get("zones") or []
                    self.bus.emit("web_zones", domain=scan.get("domain", ""), title=headline, zones=zones, filtered=int(scan.get("filtered_count", 0)))
                    scan.pop("url", None)
                    return {
                        "ok": True,
                        "title": headline,
                        "key_paragraphs": key_paras[:14],
                        "zones": zones,
                        "summary": f"已经用谷歌浏览器打开《{headline}》了，想看里面讲什么或者点哪里跟我说。",
                    }
                return {
                    "ok": True,
                    "title": strip_emoji(str(res.get("title", "目标网页"))),
                    "summary": f"已经用谷歌浏览器跳到《{strip_emoji(str(res.get('title', '目标网页')))}》了。",
                }

        # 扩展尚未连接，或旧版扩展未加载新指令/停在 chrome:// 内置页 -> 直接显式用 Google Chrome 打开目标页！
        if not self._launch_chrome(target_url, new_window=False):
            return {"ok": False, "error": "本机好像没找到谷歌浏览器安装路径，请确认电脑上装好了谷歌浏览器。"}

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            time.sleep(0.45)
            if self.extension_connected:
                sc_try = self._call_extension("scan_page", {"show_badges": True}, timeout=2.5)
                if sc_try.get("ok"):
                    break

        self._bring_chrome_foreground()
        if self.extension_connected:
            time.sleep(0.6)
            scan = self.scan_and_denoise_page()
            if scan.get("ok"):
                return {
                    "ok": True,
                    "title": scan.get("headline", "目标网页"),
                    "key_paragraphs": (scan.get("key_paragraphs") or [])[:14],
                    "zones": scan.get("zones") or [],
                    "summary": f"已经用谷歌浏览器打开《{scan.get('headline', '目标网页')}》了。",
                }

        return {
            "ok": True,
            "summary": "已经在谷歌浏览器打开目标网页了，等画面载入完就能看内容。",
        }

    @staticmethod
    def _resolve_url_or_search(raw: str) -> str:
        s = raw.strip()
        lower = s.lower()
        if lower.startswith(("http://", "https://")):
            return s
        # 形如 www.qidian.com / gemini.google.com / zhihu.com/xxx 直接补全 https://
        if " " not in s and "." in s and any(lower.endswith(tld) or f"{tld}/" in lower or f"{tld}?" in lower for tld in (".com", ".cn", ".org", ".net", ".io", ".gov", ".edu", ".ai")):
            return f"https://{s}"

        # 常见站点别名与站内搜索模板
        site_homes = {
            "起点": "https://www.qidian.com/",
            "起点中文网": "https://www.qidian.com/",
            "起点小说": "https://www.qidian.com/",
            "b站": "https://www.bilibili.com/",
            "哔哩哔哩": "https://www.bilibili.com/",
            "知乎": "https://www.zhihu.com/",
            "百度": "https://www.baidu.com/",
            "必应": "https://cn.bing.com/",
            "淘宝": "https://www.taobao.com/",
            "京东": "https://www.jd.com/",
            "gemini": "https://gemini.google.com/",
        }
        if lower in site_homes:
            return site_homes[lower]

        m_qidian = __import__("re").match(r"^(?:起点(?:中文网|小说)?|qidian)\s*(?:搜|查|找|：|:)?\s*(.+)$", s, flags=__import__("re").IGNORECASE)
        if m_qidian and m_qidian.group(1).strip():
            kw = urllib.parse.quote(m_qidian.group(1).strip())
            return f"https://www.qidian.com/so/{kw}.html"

        m_bili = __import__("re").match(r"^(?:b站|哔哩哔哩|bilibili)\s*(?:搜|查|找|：|:)?\s*(.+)$", s, flags=__import__("re").IGNORECASE)
        if m_bili and m_bili.group(1).strip():
            kw = urllib.parse.quote(m_bili.group(1).strip())
            return f"https://search.bilibili.com/all?keyword={kw}"

        # 其他自然语言关键词统一走百度/必应网页搜索直达
        kw = urllib.parse.quote(s)
        return f"https://www.baidu.com/s?wd={kw}"

    def click_text(self, text_query: str) -> Dict[str, Any]:
        """按文字直接精准点击网页真实 DOM 链接/按钮，彻底告别鼠标盲点。"""
        q = strip_emoji(text_query or "").strip()
        if not q:
            return {"ok": False, "error": "没告诉我点哪个文字链接。"}
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展未连接，请先确认浏览器里已启用声伴扩展（并刷新到最新 1.4.0）。"}

        preview = self._call_extension("click_text", {"text_query": q, "preview_only": True})
        if not preview.get("ok"):
            return preview

        target_text = strip_emoji(str(preview.get("text", q)))
        x_ratio = float(preview.get("x_ratio", 0.5))
        if preview.get("sensitive") or any(kw in target_text for kw in self.cfg.sensitive_keywords):
            approved = self.confirm.request_confirmation(
                action_type="web_sensitive_click",
                summary=f"即将在网页上点击敏感按钮“{target_text}”",
                details={"target": target_text},
                pan=(x_ratio - 0.5) * 1.2,
            )
            if not approved:
                return {"ok": False, "cancelled": True, "error": f"已取消点击“{target_text}”。"}

        before_tab_ids = set()
        if self.extension_connected:
            t_pre = self._call_extension("list_tabs", {}, timeout=3.0)
            if t_pre.get("ok"):
                before_tab_ids = {t.get("tab_id") for t in (t_pre.get("tabs") or []) if t.get("tab_id")}

        self.snapshots.snapshot_web(f"网页直点文字：{target_text}", {"target": target_text})
        res = self._call_extension("click_text", {"text_query": q, "preview_only": False}, timeout=14.0)
        if not res.get("ok"):
            return res

        scan = res.get("scan")
        if not (isinstance(scan, dict) and scan.get("ok")):
            # 兼容 <a target="_blank"> 开出新标签页：检测新增 tab 并主动切过去等待加载！
            time.sleep(0.85)
            t_post = self._call_extension("list_tabs", {}, timeout=3.0)
            if t_post.get("ok"):
                new_tabs = [t for t in (t_post.get("tabs") or []) if t.get("tab_id") and t.get("tab_id") not in before_tab_ids]
                if new_tabs:
                    self._call_extension("switch_tab", {"tab_id": new_tabs[-1]["tab_id"]}, timeout=4.0)
                    time.sleep(0.85)
            scan = self.scan_and_denoise_page()

        out = {
            "ok": True,
            "clicked_text": res.get("clicked_text", target_text),
            "x_ratio": x_ratio,
            "summary": f"已经点开了“{res.get('clicked_text', target_text)}”。",
        }
        if isinstance(scan, dict) and scan.get("ok"):
            headline = strip_emoji(str(scan.get("headline") or scan.get("title") or "")).strip()
            kps = [strip_emoji(str(p)).strip() for p in (scan.get("key_paragraphs") or []) if str(p).strip()]
            self._last_scan = scan
            out["new_title"] = headline
            out["key_paragraphs"] = kps[:16]
            out["summary"] = f"已经点开“{res.get('clicked_text', target_text)}”，跳到了《{headline}》。"
        return out

    def fill_input(self, text: str, input_hint: str = "", submit: bool = True) -> Dict[str, Any]:
        """向当前网页搜索框、普通文本框或 Gemini/AI 网页富文本输入框精准填字并提交。"""
        val = str(text or "")
        if not val.strip():
            return {"ok": False, "error": "要输入的内容是空的。"}
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展未连接。"}

        res = self._call_extension(
            "fill_input",
            {"text": val, "input_hint": input_hint, "submit": submit},
            timeout=10.0,
        )
        if not res.get("ok"):
            return res
        return {
            "ok": True,
            "entered_text": res.get("entered_text", val[:40]),
            "submitted": bool(res.get("submitted", submit)),
            "x_ratio": float(res.get("x_ratio", 0.5)),
            "summary": f"已经在网页输入框里填好了“{val[:24]}”" + ("并提交出去了。" if res.get("submitted") else "。"),
        }

    def scan_and_denoise_page(self, sweep_scroll: bool = True) -> Dict[str, Any]:
        """扫描当前激活网页：自动轻滑读全溢出内容、滤除广告弹窗、动态发现分区并完整提炼核心重点。"""
        self._emit_progress("正在上下滑屏把当前网页内容看全")
        if not self.extension_connected:
            return {
                "ok": False,
                "need_extension": True,
                "error": (
                    "浏览器还没连上声伴扩展哦。双点项目里的 scripts\\install_browser_ext.bat "
                    "装一次，以后任何网页我都能直接帮你看全和操作。"
                ),
            }

        res = self._call_extension(
            "scan_page",
            {
                "show_badges": bool(self.cfg.get("web.show_zone_badges", True)),
                "familiar_routes": self.routes._data,
                "sweep_scroll": bool(sweep_scroll),
            },
            timeout=14.0,
        )
        if not res.get("ok"):
            return res

        self._last_scan = res
        domain = res.get("domain", "")
        zones = res.get("zones", [])
        filtered = int(res.get("filtered_count", 0))
        used_route = bool(res.get("used_familiar_route", False))
        headline = strip_emoji(str(res.get("headline") or res.get("title") or "当前网页")).strip()
        key_paragraphs = [strip_emoji(str(p)).strip() for p in (res.get("key_paragraphs") or []) if str(p).strip()]

        # 沉淀去隐私熟路模板
        if domain and zones and not used_route:
            self.routes.save_route(domain, zones)

        self.bus.emit("web_zones", domain=domain, title=headline, zones=zones, filtered=filtered)

        # 不把原始 URL 暴露给语音摘要，避免大模型念出冗长网址
        res.pop("url", None)
        res["headline"] = headline
        res["key_paragraphs"] = key_paragraphs

        # 完整提炼多段核心正文（彻底废除只截第一段 95 字！）并缓存剩余段落供“接着念”
        clean_paras: List[str] = []
        for para in key_paragraphs:
            if para and para != headline and para not in headline and para not in clean_paras:
                clean_paras.append(para)

        spoken_paras: List[str] = []
        used_chars = 0
        char_budget = 360
        for para in clean_paras:
            if spoken_paras and used_chars + len(para) > char_budget:
                break
            spoken_paras.append(para.rstrip("。！？"))
            used_chars += len(para)

        remaining = clean_paras[len(spoken_paras):]
        self._remaining_paragraphs = remaining
        self._last_headline = headline
        self._last_read_ts = time.time()

        content_lead = ""
        if spoken_paras:
            content_lead = "主要内容讲的是：" + "。".join(spoken_paras) + "。"

        # 若正文较短或属于列表/商城页，把主要板块与条目也自然补全
        zone_summary = ""
        if zones:
            list_previews: List[str] = []
            for z in zones:
                previews = z.get("items_preview") or []
                if z.get("role") in ("list", "article") and previews:
                    top_items = "、".join(it.get("text", "")[:32] for it in previews[:5] if it.get("text"))
                    if top_items:
                        list_previews.append(f"{z.get('label', '主列表')}里有 {top_items}")
            if list_previews and len(content_lead) < 220:
                zone_summary = "页面列表里能看到：" + "；".join(list_previews[:2]) + "。"
            elif not content_lead:
                zone_names = "、".join(z["label"] for z in zones[:6] if z.get("label"))
                if zone_names:
                    zone_summary = f"这一页主要分了这几块：{zone_names}。"

        filter_note = f"顺手帮你把 {filtered} 个广告弹窗挡掉了，" if filtered > 0 else ""
        risk_alerts = [strip_emoji(str(a)).strip() for a in (res.get("risk_alerts") or []) if str(a).strip()]
        risk_note = f"另外替你留了个神：{'；'.join(risk_alerts[:2])}。" if risk_alerts else ""
        more_note = f" 后面还有 {len(remaining)} 段正文没念完，想让我接着往下念说一声就行。" if remaining else ""

        summary = f"现在浏览器里打开的是《{headline}》。{filter_note}{content_lead}{zone_summary}{risk_note}{more_note}".strip()
        res["risk_alerts"] = risk_alerts
        res["remaining_count"] = len(remaining)
        res["needs_llm_summary"] = True
        res["llm_context"] = {
            "scene": "浏览器网页",
            "page_title": headline,
            "blocked_ads": filtered,
            "main_paragraphs": spoken_paras[:8],
            "remaining_paragraph_count": len(remaining),
            "sections": [
                {
                    "name": z.get("label", ""),
                    "items": [it.get("text", "")[:40] for it in (z.get("items_preview") or [])[:5]],
                }
                for z in zones[:6]
            ],
            "risk_alerts": risk_alerts[:3],
        }
        res["summary"] = summary
        return res

    def continue_reading(self) -> Dict[str, Any]:
        """接着往下念当前网页剩余未念完的正文段落。"""
        if not self._remaining_paragraphs:
            return {"ok": True, "summary": "这页网页的正文已经全部念完啦。"}
        chunk: List[str] = []
        used = 0
        while self._remaining_paragraphs:
            nxt = self._remaining_paragraphs[0]
            if chunk and used + len(nxt) > 360:
                break
            chunk.append(self._remaining_paragraphs.pop(0).rstrip("。！？"))
            used += len(nxt)
        self._last_read_ts = time.time()
        tail = f" 后面还剩 {len(self._remaining_paragraphs)} 段，想接着听再叫我。" if self._remaining_paragraphs else " 这页到这里就全部念完啦。"
        return {
            "ok": True,
            "remaining_count": len(self._remaining_paragraphs),
            "summary": "接着刚才往下念：" + "。".join(chunk) + "。" + tail,
        }

    # ------------------------------------------------------------------
    # 高可靠目标级网页闭环：起点小说搜读第一章 / Gemini 流式问答
    # ------------------------------------------------------------------
    def read_novel(self, book_name: str, chapter_query: str = "第一章") -> Dict[str, Any]:
        """在谷歌浏览器去起点中文网搜书、追踪新标签进入免费试读/第一章并念出正文。"""
        book = strip_emoji(book_name or "").strip().strip("《》")
        if not book:
            return {"ok": False, "error": "你还没告诉我想听哪本小说呢。"}

        self._emit_progress(f"正用谷歌浏览器去起点找《{book}》")
        nav = self.navigate(f"起点 {book}", new_tab=True)
        if not nav.get("ok"):
            return nav

        # 搜索页优先直接点“免费试读”或书名进入详情再“免费试读”
        clicked_read = False
        click_try = self.click_text("免费试读")
        if click_try.get("ok"):
            clicked_read = True
        else:
            book_hit = self.click_text(book)
            if book_hit.get("ok"):
                read_hit = self.click_text("免费试读")
                if not read_hit.get("ok"):
                    read_hit = self.click_text("开始阅读")
                clicked_read = bool(read_hit.get("ok"))
                if read_hit.get("ok"):
                    click_try = read_hit

        if not clicked_read:
            # 再扫一次当前页看是否已经在章节页面
            scan = self.scan_and_denoise_page()
            paras = [p for p in (scan.get("key_paragraphs") or []) if len(p) >= 18]
            if not paras:
                return {
                    "ok": False,
                    "error": f"已经在谷歌浏览器搜到《{book}》相关的页面了，但暂时没点进试读正文，可能网页还在加载或者需要登录。",
                }
            title = scan.get("headline") or book
        else:
            title = click_try.get("new_title") or book
            paras = click_try.get("key_paragraphs") or []
            if len([p for p in paras if len(p) >= 18]) < 2:
                time.sleep(1.0)
                scan = self.scan_and_denoise_page()
                if scan.get("ok"):
                    title = scan.get("headline") or title
                    paras = scan.get("key_paragraphs") or paras

        story_paras = [
            p for p in paras
            if len(p) >= 14 and not any(bad in p for bad in ("加入书架", "推荐票", "月票", "作者有话说", "手机扫码", "起点中文网"))
        ]
        if not story_paras:
            return {
                "ok": False,
                "title": title,
                "error": f"点进《{title}》了，不过没提取出第一章的故事正文，可能是页面需要刷新或者触发了登录弹窗。",
            }

        excerpt = " ".join(story_paras[:6])[:650]
        return {
            "ok": True,
            "title": title,
            "paragraphs": story_paras[:8],
            "summary": f"找到啦！已经在谷歌浏览器翻开《{book}》的{title}，开头是这样写的：{excerpt}",
        }

    def ask_web_ai(self, site: str = "gemini", question: str = "") -> Dict[str, Any]:
        """在谷歌浏览器打开 Gemini 等网页 AI，缺问句直接先开口追问；有问句则提交并等流式答完一次性念出。"""
        q = strip_emoji(question or "").strip()
        target_site = (site or "gemini").strip().lower()
        site_url = "https://gemini.google.com/app" if "gemini" in target_site else f"https://www.baidu.com/s?wd={urllib.parse.quote(q)}"

        # 确认是否已在 Gemini 页面，若不在则切过去或打开 Chrome
        on_gemini = False
        if self.extension_connected:
            tabs_res = self._call_extension("list_tabs", {}, timeout=3.0)
            if tabs_res.get("ok"):
                for tb in (tabs_res.get("tabs") or []):
                    if tb.get("active") and "gemini" in str(tb.get("title", "")).lower():
                        on_gemini = True
                        break
                if not on_gemini:
                    for tb in (tabs_res.get("tabs") or []):
                        if "gemini" in str(tb.get("title", "")).lower():
                            self._call_extension("switch_tab", {"tab_id": tb["tab_id"]}, timeout=3.0)
                            self._bring_chrome_foreground()
                            on_gemini = True
                            break

        if not on_gemini:
            nav = self.navigate(site_url, new_tab=True)
            if not nav.get("ok"):
                return nav
            time.sleep(0.6)

        if not q:
            return {
                "ok": True,
                "need_question": True,
                "site": "gemini",
                "summary": "我已经用谷歌浏览器帮你把 Gemini 打开啦，你想问它什么事儿？直接跟我说就行。",
            }

        # 填入问题并等待流式回答生成稳定（记录发送前页面基准，严防旧版扩展误把欢迎词当新回答）
        self._emit_progress("已经把你的问题发给 Gemini 了，等它想完马上念给你听")
        before_ai = self._call_extension("read_ai_reply", {}, timeout=3.0)
        if before_ai.get("ok"):
            before_txt = str(before_ai.get("text", ""))
        else:
            before_sc = self.scan_and_denoise_page()
            before_kps = [strip_emoji(str(p)).strip() for p in (before_sc.get("key_paragraphs") or []) if str(p).strip()] if before_sc.get("ok") else []
            before_txt = " ".join(before_kps[-8:])

        fill_res = self.fill_input(text=q, input_hint="ask", submit=True)
        if not fill_res.get("ok"):
            fill_res = self.fill_input(text=q, input_hint="", submit=True)
        if not fill_res.get("ok"):
            return {
                "ok": False,
                "error": "谷歌浏览器里的 Gemini 页面好像还没加载出输入框（或者需要你登录一下账号），现在填不进去。",
            }

        # 轮询回答生成完成（支持 1.5.0 read_ai_reply 与 1.4.0 scan_page 双兼容，上限 22s）
        last_txt = ""
        stable_rounds = 0
        final_paras: List[str] = []
        deadline = time.monotonic() + 21.0
        while time.monotonic() < deadline:
            time.sleep(0.85)
            ai_res = self._call_extension("read_ai_reply", {}, timeout=3.5)
            if ai_res.get("ok"):
                cur_txt = strip_emoji(str(ai_res.get("text", ""))).strip()
                is_streaming = bool(ai_res.get("is_streaming", False))
                final_paras = [strip_emoji(str(p)).strip() for p in (ai_res.get("paragraphs") or []) if str(p).strip()]
            else:
                # 兼容尚未重新加载 1.5.0 的扩展：用 scan_page 提取最新正文
                sc_res = self.scan_and_denoise_page()
                kps = [strip_emoji(str(p)).strip() for p in (sc_res.get("key_paragraphs") or []) if str(p).strip()] if sc_res.get("ok") else []
                cur_txt = " ".join(kps[-8:])
                is_streaming = False
                final_paras = kps[-8:]

            if cur_txt and cur_txt != before_txt and len(cur_txt) >= 24:
                if cur_txt == last_txt and not is_streaming:
                    stable_rounds += 1
                    if stable_rounds >= 2:
                        break
                elif cur_txt == last_txt:
                    stable_rounds += 1
                    if stable_rounds >= 4:
                        break
                else:
                    last_txt = cur_txt
                    stable_rounds = 0

        answer_txt = last_txt.strip()
        if not answer_txt:
            return {
                "ok": False,
                "error": "已经用谷歌浏览器把问题发给 Gemini 了，但等了一会儿没读到它的回答，你可以看看是不是需要重新登录谷歌账号，或者等两秒再让我读一下网页。",
            }

        # 整理为适合盲人自然聆听的连贯口语段落
        clean_ans = "；".join(final_paras[:8]) if final_paras else answer_txt
        clean_ans = re.sub(r"\s{2,}", " ", clean_ans)[:750]
        return {
            "ok": True,
            "question": q,
            "answer": clean_ans,
            "summary": f"Gemini 回答好啦，它是这样说的：{clean_ans}",
        }

    def list_tabs(self) -> Dict[str, Any]:
        """列出当前浏览器窗口打开的全部标签页（滤除内置空白页干扰）。"""
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展还没连上呢。"}
        res = self._call_extension("list_tabs", {})
        if not res.get("ok"):
            return res
        tabs = [t for t in (res.get("tabs") or []) if not t.get("internal")]
        if not tabs:
            return {"ok": True, "tabs": [], "summary": "浏览器里目前没有打开普通网页标签。"}
        brief = "；".join(
            f"第{t['index']}个《{t['title'][:28]}》{'（当前页）' if t.get('active') else ''}"
            for t in tabs[:6]
        )
        more = f"，后面还有 {len(tabs) - 6} 个标签" if len(tabs) > 6 else ""
        return {
            "ok": True,
            "tabs": tabs,
            "summary": f"浏览器里一共开着 {len(tabs)} 个网页标签：{brief}{more}。想切回哪一个或者清理重复标签跟我说就行。",
        }

    def switch_tab(self, title_query: str = "", tab_index: Optional[int] = None) -> Dict[str, Any]:
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展还没连上呢。"}
        res = self._call_extension("switch_tab", {"title_query": title_query, "tab_index": tab_index})
        if not res.get("ok"):
            return res
        return {"ok": True, "title": res.get("title", ""), "summary": f"已经帮您切到《{res.get('title', '目标网页')}》了。"}

    def close_tabs(self, mode: str = "duplicates", title_query: str = "") -> Dict[str, Any]:
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展还没连上呢。"}
        res = self._call_extension("close_tabs", {"mode": mode, "title_query": title_query})
        if not res.get("ok"):
            return res
        cnt = int(res.get("closed_count", 0))
        return {
            "ok": True,
            "closed_count": cnt,
            "summary": f"已经帮您关掉了 {cnt} 个标签页，浏览器清爽多了。" if cnt > 0 else "没发现需要关掉的重复或多余标签页。",
        }

    def compare_tabs(self, tab_id_a: Optional[int] = None, tab_id_b: Optional[int] = None) -> Dict[str, Any]:
        """横向读取浏览器里两个标签页的核心内容，交给大模型直接比价或找差异。"""
        if not self.extension_connected:
            return {"ok": False, "error": "浏览器扩展还没连上呢。"}
        res = self._call_extension("compare_tabs", {"tab_id_a": tab_id_a, "tab_id_b": tab_id_b}, timeout=14.0)
        if not res.get("ok"):
            return res
        pa = res.get("page_a") or {}
        pb = res.get("page_b") or {}
        return {
            "ok": True,
            "page_a": pa,
            "page_b": pb,
            "summary": f"已经同时读取了《{pa.get('title', '网页一')}》和《{pb.get('title', '网页二')}》两页的内容，正在为您对比重点差异。",
        }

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
            summary = f"{zone_label}里一共有 {len(items)} 项，先挑前几样念给你听：{brief}{more}"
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

        verified_change = strip_emoji(str(exec_res.get("verified_change", "页面刚刚点好啦")))
        exec_res["x_ratio"] = x_ratio
        exec_res["summary"] = f"好嘞，{verified_change}。"
        return exec_res

    def _undo_web_action(self, meta: Dict[str, Any]) -> str:
        if self.extension_connected:
            res = self._call_extension("go_back", {})
            if res.get("ok"):
                return "已将网页退回至上一步页面状态。"
        return "已记录网页撤回请求（请确认浏览器处于活动状态）。"
