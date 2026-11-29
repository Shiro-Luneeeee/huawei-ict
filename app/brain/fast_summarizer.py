"""常驻热连接大模型极速总结器 (`FastSummarizer`)：

专门负责把本地 MCP 毫秒级采集到的全景现场数据（可见窗口、文件窗口左栏与当前文件夹、
网页长正文、聊天通知等）交给真正的华为云 DeepSeek-V4.1-Flash 大模型进行深度理解，
并翻译成普通盲人朋友一听就懂的温暖生活大白话（绝不堆电脑术语、绝不冷启动等 18 秒）。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import httpx

from app.config import APP_ROOT, AppConfig
from app.events import EventBus, strip_emoji

logger = logging.getLogger("shengban.brain.summarizer")

_SUMMARIZER_SYSTEM_PROMPT = (
    "你是“声伴”，一位正坐在完全不懂电脑知识的盲人好朋友身旁、说话温柔自然又聪明的明眼搭档。\n"
    "现在你已经替朋友把电脑画面或资料看清楚了，下面是你看到的真实信息。请你像真人聊天一样，用 2 到 5 句顺口、有条理的大白话讲给朋友听。\n"
    "【最高铁律——把朋友当完全不懂电脑的普通人】\n"
    "1. 绝对不要说专业电脑术语：严禁出现 cmd、命令行、终端、PowerShell、文件资源管理器、Explorer、句柄、进程、路径、C盘反斜杠、__pycache__、.py、.json、.bat、.exe、UIA、OCR、MCP、DOM、插件、扩展、控件、缓存、核验、数据行 等词。\n"
    "2. 把电脑事物翻译成生活大白话：\n"
    "   - 正在跑声伴的黑框 → 说成“运行声伴的黑色小窗口”（顺口提一句不用管它）；\n"
    "   - 看文件的窗口 → 说成“看文件的窗口”；\n"
    "   - 左侧列表 → 说成“左边那一排常用的地方，有桌面、下载、文档这些……”；\n"
    "   - 当前打开的文件夹 → 说成“中间现在打开的是‘某某’文件夹，里面主要放着……”（只挑普通人关心的文件夹和文档，忽略代码缓存和杂项）；\n"
    "   - 网页/长文/聊天 → 先用一句话讲清整体是什么，再按逻辑讲最要紧的重点。\n"
    "3. 有主有次、先全景再细节：如果屏幕上摆着不止一个窗口（比如既开着看文件的窗口，又开着跑声伴的黑色小窗口），先一句交代全局有哪几个窗口、各在干啥，再重点把朋友正关心的那个窗口从左到右讲明白。\n"
    "4. 说话自然亲切、控制篇幅：总字数控制在 70 到 165 字之间，一口气顺畅说完，别分点写“1. 2. 3.”，别念网址，结尾顺口轻轻问一句朋友接下来想打开哪一个或要不要细听。"
)


class FastSummarizer:
    """后台常驻零 MCP 的 `codearts serve` 热实例 + 本地 HTTP 直连总结通道。"""

    def __init__(self, cfg: AppConfig, event_bus: EventBus) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.exe_path: Optional[str] = cfg.find_codearts_exe()
        self.port: int = int(cfg.get("brain.summarizer_port", 18772))
        self.base_url: str = f"http://127.0.0.1:{self.port}"
        # 必须放在已信任的 scripts/ 子目录下，确保零交互确认直接启动
        self._ctx_dir: Path = APP_ROOT / "scripts" / "_summarizer_ctx"

        self._lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._session_id: Optional[str] = None
        self._session_turns: int = 0
        self._ready: bool = False
        self._warmed: bool = False
        self._stop_flag = threading.Event()
        self._active_client: Optional[httpx.Client] = None

    @property
    def is_available(self) -> bool:
        return bool(self.exe_path and Path(self.exe_path).exists() and self.cfg.has_codearts_auth)

    @staticmethod
    def _is_port_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except Exception:
            return False

    def _prepare_zero_mcp_ctx(self) -> None:
        self._ctx_dir.mkdir(parents=True, exist_ok=True)
        deny_all = {
            k: "deny"
            for k in ("bash", "write", "edit", "read", "glob", "grep", "list", "webfetch", "task", "todowrite", "todoread", "skill")
        }
        cfg_obj = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {},
            "lsp": False,
            "tools": {k: False for k in deny_all},
            "permission": deny_all,
            "agent": {
                "build": {
                    "mode": "primary",
                    "permission": {k: "deny" for k in deny_all},
                }
            },
        }
        for rel in ("opencode.json", "codearts_cli.json", "codeagent.json", ".opencode/codearts.json"):
            p = self._ctx_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(cfg_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    def start_async(self) -> None:
        """后台静默拉起热常驻总结服务并预热一次短会话，开机后随时秒级总结。"""
        if not self.is_available:
            return
        self._stop_flag.clear()
        threading.Thread(target=self._boot_and_warmup, name="shengban-fast-summarizer", daemon=True).start()

    def _boot_and_warmup(self) -> None:
        if not self._ensure_server():
            return
        self._warmed = True
        logger.info("声伴热常驻大模型总结服务就绪（端口=%d）", self.port)

    def _ensure_server(self) -> bool:
        if self._stop_flag.is_set() or not self.is_available:
            return False
        if self._is_port_open(self.port):
            self._ready = True
            return True
        with self._lock:
            if self._is_port_open(self.port):
                self._ready = True
                return True
            self._prepare_zero_mcp_ctx()
            env = os.environ.copy()
            env["CODEARTS_CLI_AK"] = self.cfg.codearts_ak
            env["CODEARTS_CLI_SK"] = self.cfg.codearts_sk
            env["PYTHONUTF8"] = "1"
            no_proxy_val = ".myhuaweicloud.com,.huaweicloud.com,localhost,127.0.0.1"
            existing_np = env.get("NO_PROXY") or env.get("no_proxy") or ""
            env["NO_PROXY"] = f"{existing_np},{no_proxy_val}".strip(",")
            env["no_proxy"] = env["NO_PROXY"]

            try:
                self._proc = subprocess.Popen(
                    [self.exe_path, "serve", "--hostname", "127.0.0.1", "--port", str(self.port)],
                    cwd=str(self._ctx_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:
                logger.warning("启动常驻总结服务失败: %s", exc)
                return False

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and not self._stop_flag.is_set():
            if self._is_port_open(self.port):
                self._ready = True
                logger.info("常驻大模型总结服务已就绪: %s", self.base_url)
                return True
            if self._proc and self._proc.poll() is not None:
                break
            time.sleep(0.20)
        return False

    def _parse_model_pair(self) -> Dict[str, str]:
        raw = str(self.cfg.get("brain.codearts_model", "huaweicloud-maas/deepseek-v4.1-flash") or "").strip()
        if "/" in raw:
            prov, mid = raw.split("/", 1)
            return {"providerID": prov.strip(), "modelID": mid.strip()}
        return {"providerID": "huaweicloud-maas", "modelID": raw or "deepseek-v4.1-flash"}

    def _call_session_prompt(self, prompt_text: str, timeout_sec: float = 16.0) -> Optional[str]:
        with self._req_lock:
            if self._stop_flag.is_set() or not self._ensure_server():
                return None
            model_obj = self._parse_model_pair()
            client = httpx.Client(timeout=timeout_sec, trust_env=False)
            self._active_client = client
            try:
                if not self._session_id or self._session_turns >= 14:
                    rs = client.post(f"{self.base_url}/session", json={"title": "shengban-summary"}, timeout=5.0)
                    if rs.status_code != 200:
                        return None
                    self._session_id = rs.json().get("id")
                    self._session_turns = 0
                if not self._session_id:
                    return None

                full_prompt = (
                    f"{_SUMMARIZER_SYSTEM_PROMPT}\n\n{prompt_text}"
                    if self._session_turns == 0
                    else prompt_text
                )
                rm = client.post(
                    f"{self.base_url}/session/{self._session_id}/message",
                    json={
                        "model": model_obj,
                        "parts": [{"type": "text", "text": full_prompt}],
                    },
                    timeout=timeout_sec,
                )
                if rm.status_code != 200:
                    self._session_id = None
                    return None
                data = rm.json()
                text_parts = [
                    str(pt.get("text", ""))
                    for pt in (data.get("parts") or [])
                    if isinstance(pt, dict) and pt.get("type") == "text" and pt.get("text")
                ]
                reply = strip_emoji("".join(text_parts)).strip()
                if reply:
                    self._session_turns += 1
                    return reply
                return None
            except Exception as exc:
                logger.debug("常驻总结通道调用降级: %s", exc)
                self._session_id = None
                return None
            finally:
                self._active_client = None
                try:
                    client.close()
                except Exception:
                    pass

    def summarize_for_blind(
        self,
        user_question: str,
        context_data: Dict[str, Any],
        is_cancelled: Optional[Callable[[], bool]] = None,
        timeout_sec: float = 16.0,
    ) -> Optional[str]:
        """用真正的大模型理解采集好的全景事实，并输出温暖自然的普通人大白话总结。"""
        if not self.is_available or (is_cancelled and is_cancelled()):
            return None
        # 精简送入大模型的事实包，去掉冗长坐标/无关字段以加快推理速度
        compact_json = json.dumps(context_data, ensure_ascii=False)[:3200]
        prompt = (
            f"朋友刚刚问你：“{strip_emoji(user_question).strip()}”\n"
            f"下面是刚才替朋友看到的真实画面与信息（仅作参考，严禁照念里面的英文技术字段）：\n"
            f"{compact_json}\n\n"
            f"请直接用坐在身旁的明眼好朋友语气，用 2 到 5 句普通人完全听得懂的生活大白话回答朋友。"
            f"如果屏幕上开了不止一个窗口，先说清有哪几个窗口及各自在干嘛，再把最主要窗口的左边列表和中间内容有条理地讲清楚；"
            f"绝不要出现 cmd、文件资源管理器、Explorer、路径、句柄、扩展、OCR、UIA、__pycache__ 或文件后缀等电脑术语。"
        )
        t0 = time.monotonic()
        reply = self._call_session_prompt(prompt, timeout_sec=timeout_sec)
        if is_cancelled and is_cancelled():
            return None
        if reply:
            logger.info("大模型人话总结完成（耗时=%.2fs, 字数=%d）", time.monotonic() - t0, len(reply))
        return reply

    def interrupt(self) -> None:
        """用户按 Esc 或新说话时立刻中止在途 HTTP 总结请求。"""
        c = self._active_client
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_flag.set()
        self.interrupt()
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._ready = False
        self._session_id = None
