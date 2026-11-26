"""标准多源 stdio MCP 常驻连接池 + 运行时安全护栏（作用域隔离、先查后动硬锁、2 次失败熔断、外部敏感确认）。"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
import json
import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app.config import APP_ROOT, AppConfig
from app.events import strip_emoji
from app.safety.confirm_gate import ConfirmGate

logger = logging.getLogger("shengban.mcp_hub")

_EXPLORE_TOOLS: Set[str] = {
    "file_search",
    "excel_inspect",
    "doc_read",
    "steam_list_installed_games",
    "music_list_playlists",
    "music_list_tracks",
    "web_direct_search",
    "web_fetch_clean_page",
    "browser_scan_current_page",
    "browser_open_and_snapshot",
    "screen_inspect_current",
    "desktop_inspect_ui",
    "desktop_find_wechat_file",
    "notification_list_recent",
    "app_list_installed_or_running",
    "media_transport_control",
    "system_health_and_status",
}

_GENERIC_PLAYLIST_WORDS = {
    "", "歌单", "我的歌单", "那个歌单", "音乐列表", "列表", "歌", "我的音乐", "播放列表",
}


@dataclass
class MCPServerSpec:
    name: str
    command: str
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    builtin: bool = True
    enabled: bool = True


@dataclass
class TurnGuardState:
    """单回合执行护栏状态：追踪已探路工具、工具作用域白名单、失败次数与熔断标志。"""

    max_failures_per_tool: int = 2
    allowed_servers: Optional[Set[str]] = None
    inspected_tools: Set[str] = field(default_factory=set)
    tool_failures: Dict[str, int] = field(default_factory=dict)
    circuit_broken_tools: Set[str] = field(default_factory=set)
    call_history: List[Dict[str, Any]] = field(default_factory=list)

    def record_success(self, server: str, tool: str, args: Dict[str, Any]) -> None:
        self.inspected_tools.add(tool)
        self.tool_failures[tool] = 0
        self.call_history.append({"server": server, "tool": tool, "args": args, "ok": True})

    def record_failure(self, server: str, tool: str, args: Dict[str, Any]) -> int:
        cnt = self.tool_failures.get(tool, 0) + 1
        self.tool_failures[tool] = cnt
        if cnt >= self.max_failures_per_tool:
            self.circuit_broken_tools.add(tool)
        self.call_history.append({"server": server, "tool": tool, "args": args, "ok": False})
        return cnt


class _ServerConnection:
    """在独立 asyncio Task 中维护一条长生命周期 stdio MCP ClientSession（严格同一 Task 进出 AsyncExitStack）。"""

    def __init__(self, spec: MCPServerSpec, loop: asyncio.AbstractEventLoop) -> None:
        self.spec = spec
        self.loop = loop
        self.session: Optional[ClientSession] = None
        self.tools: List[Dict[str, Any]] = []
        self.ready = False
        self.error: str = ""
        self._ready_event = threading.Event()
        self._stop_event: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task[Any]] = None

    def start(self, timeout_sec: float = 10.0) -> bool:
        self._ready_event.clear()
        fut = asyncio.run_coroutine_threadsafe(self._spawn_task(), self.loop)
        fut.result(timeout=3.0)
        self._ready_event.wait(timeout=timeout_sec)
        return self.ready

    async def _spawn_task(self) -> None:
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._lifecycle_loop(), name=f"mcp-conn-{self.spec.name}")

    async def _lifecycle_loop(self) -> None:
        merged_env = os.environ.copy()
        merged_env["PYTHONUTF8"] = "1"
        merged_env["PYTHONIOENCODING"] = "utf-8"
        merged_env.update(self.spec.env)
        params = StdioServerParameters(
            command=self.spec.command,
            args=self.spec.args,
            env=merged_env,
            cwd=str(APP_ROOT),
        )
        try:
            async with AsyncExitStack() as stack:
                read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                await session.initialize()
                listed = await session.list_tools()
                self.session = session
                self.tools = [
                    {
                        "server": self.spec.name,
                        "name": t.name,
                        "description": t.description or "",
                        "input_schema": getattr(t, "inputSchema", {}) or {},
                    }
                    for t in listed.tools
                ]
                self.ready = True
                self._ready_event.set()
                assert self._stop_event is not None
                await self._stop_event.wait()
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.ready = False
            logger.warning("MCP Server [%s] 会话结束/失败: %s", self.spec.name, self.error)
            self._ready_event.set()
        finally:
            self.session = None
            self.ready = False

    def close(self, timeout_sec: float = 4.0) -> None:
        if self._stop_event is not None and self.loop.is_running():
            def _trigger() -> None:
                if self._stop_event and not self._stop_event.is_set():
                    self._stop_event.set()

            self.loop.call_soon_threadsafe(_trigger)
            if self._task is not None:
                try:
                    fut = asyncio.run_coroutine_threadsafe(self._await_task_done(), self.loop)
                    fut.result(timeout=timeout_sec)
                except Exception:
                    pass

    async def _await_task_done(self) -> None:
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=2.5)
            except Exception:
                self._task.cancel()


class MCPHub:
    """声伴统一多源 MCP 总线：管理常驻 ClientSession 连接、工具白名单裁剪、先查后动锁与 2 次熔断。"""

    def __init__(
        self,
        cfg: AppConfig,
        confirm_gate: Optional[ConfirmGate] = None,
        on_stage: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.confirm = confirm_gate
        self.on_stage = on_stage

        self._specs: Dict[str, MCPServerSpec] = self._build_specs(cfg)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._loop_ready = threading.Event()
        self._conns: Dict[str, _ServerConnection] = {}
        self._start_lock = threading.Lock()
        self._call_lock = threading.RLock()
        self._started = False

    @staticmethod
    def _build_specs(cfg: AppConfig) -> Dict[str, MCPServerSpec]:
        py = sys.executable
        base = APP_ROOT / "app" / "mcp_servers"
        specs: Dict[str, MCPServerSpec] = {
            "shengban_office_mcp": MCPServerSpec(
                name="shengban_office_mcp",
                command=py,
                args=[str((base / "office_files_mcp.py").resolve())],
                builtin=True,
                enabled=True,
            ),
            "shengban_media_mcp": MCPServerSpec(
                name="shengban_media_mcp",
                command=py,
                args=[str((base / "media_game_mcp.py").resolve())],
                builtin=True,
                enabled=True,
            ),
            "shengban_web_mcp": MCPServerSpec(
                name="shengban_web_mcp",
                command=py,
                args=[str((base / "web_research_mcp.py").resolve())],
                builtin=True,
                enabled=True,
            ),
            "shengban_comm_mcp": MCPServerSpec(
                name="shengban_comm_mcp",
                command=py,
                args=[str((base / "comm_system_mcp.py").resolve())],
                builtin=True,
                enabled=True,
            ),
            "shengban_desktop_mcp": MCPServerSpec(
                name="shengban_desktop_mcp",
                command=py,
                args=[str((base / "desktop_vision_mcp.py").resolve())],
                builtin=True,
                enabled=True,
            ),
        }

        # 支持通过 config.yaml 动态挂接外部开源 MCP（如 @playwright/mcp）
        extra = cfg.get("mcp.servers", {}) or {}
        if isinstance(extra, dict):
            for name, raw in extra.items():
                if not isinstance(raw, dict) or not raw.get("enabled", False):
                    continue
                cmd = raw.get("command")
                args: List[str] = []
                if isinstance(cmd, list) and cmd:
                    args = [str(x) for x in cmd[1:]]
                    cmd = str(cmd[0])
                elif isinstance(cmd, str):
                    args = [str(x) for x in (raw.get("args") or [])]
                else:
                    continue
                resolved_cmd = shutil.which(cmd) or cmd
                specs[str(name)] = MCPServerSpec(
                    name=str(name),
                    command=resolved_cmd,
                    args=args,
                    env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
                    builtin=False,
                    enabled=True,
                )
        return specs

    @property
    def server_names(self) -> List[str]:
        return [name for name, sp in self._specs.items() if sp.enabled]

    def server_opencode_entries(self, enabled_servers: Optional[List[str]] = None) -> Dict[str, Any]:
        """生成供 CodeArts CLI opencode.json 使用的标准 mcp 字段。"""
        allow_set = set(enabled_servers) if enabled_servers is not None else None
        out: Dict[str, Any] = {}
        for name, sp in self._specs.items():
            if not sp.enabled:
                continue
            is_enabled = True if allow_set is None else (name in allow_set)
            entry: Dict[str, Any] = {
                "type": "local",
                "command": [sp.command] + list(sp.args),
                "enabled": is_enabled,
            }
            if sp.env:
                entry["environment"] = dict(sp.env)
            out[name] = entry
        return out

    def start(self, server_names: Optional[List[str]] = None) -> Dict[str, bool]:
        with self._start_lock:
            if not self._started:
                self._loop_ready.clear()
                self._thread = threading.Thread(target=self._run_loop, name="shengban-mcphub-loop", daemon=True)
                self._thread.start()
                self._loop_ready.wait(timeout=4.0)
                self._started = True

            targets = server_names if server_names is not None else self.server_names
            status: Dict[str, bool] = {}
            for name in targets:
                spec = self._specs.get(name)
                if not spec or not spec.enabled:
                    continue
                conn = self._conns.get(name)
                if conn and conn.ready:
                    status[name] = True
                    continue
                if conn:
                    conn.close()
                assert self._loop is not None
                conn = _ServerConnection(spec, self._loop)
                self._conns[name] = conn
                status[name] = conn.start(timeout_sec=10.0)
            return status

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
            except Exception:
                pass

    def stop(self) -> None:
        with self._start_lock:
            if not self._started:
                return
            for conn in list(self._conns.values()):
                conn.close()
            self._conns.clear()
            if self._loop and self._loop.is_running():
                self._loop.call_soon_threadsafe(self._loop.stop)
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=3.0)
            self._loop = None
            self._started = False

    def _ensure_server(self, server_name: str) -> _ServerConnection:
        if not self._started or server_name not in self._conns or not self._conns[server_name].ready:
            res = self.start([server_name])
            if not res.get(server_name):
                err = self._conns.get(server_name).error if server_name in self._conns else "未配置该服务"
                raise RuntimeError(f"连接 MCP 服务 [{server_name}] 失败：{err}")
        conn = self._conns[server_name]
        if not conn.ready or conn.session is None:
            raise RuntimeError(f"MCP 服务 [{server_name}] 未就绪")
        return conn

    def list_tools(self, allowed_servers: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """返回真实 MCP Server 握手枚举的工具定义列表，支持按当前 Skill 做视野裁剪。"""
        targets = allowed_servers if allowed_servers is not None else self.server_names
        self.start(targets)
        out: List[Dict[str, Any]] = []
        for name in targets:
            conn = self._conns.get(name)
            if conn and conn.ready:
                out.extend(conn.tools)
        return out

    def _enforce_external_sensitive_gate(self, server_name: str, tool_name: str, arguments: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        spec = self._specs.get(server_name)
        if spec and spec.builtin:
            return None  # 内置服务由命名管道内的 ConfirmGate 严格护栏保护
        if self.confirm is None:
            return None
        joined = f"{tool_name} {json.dumps(arguments, ensure_ascii=False)}".lower()
        sensitive_kws = list(self.cfg.sensitive_keywords) + ["delete", "remove", "pay", "submit", "send", "click_submit"]
        hit = next((kw for kw in sensitive_kws if kw.lower() in joined), None)
        if hit:
            ok = self.confirm.request_confirmation(
                action_type="external_mcp_sensitive",
                summary=f"即将通过扩展工具执行可能涉及“{hit}”的操作",
                details={"server": server_name, "tool": tool_name, "args": arguments},
            )
            if not ok:
                return {"ok": False, "cancelled": True, "error": "已经取消这个敏感操作啦。"}
        return None

    def _enforce_inspect_before_act(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
        turn_state: TurnGuardState,
    ) -> Optional[Dict[str, Any]]:
        """关卡 3 运行时先查后动锁：执行前如未摸清真实对象目录，自动先行通过 MCP 探路校验，模糊即拦截追问。"""
        if tool_name == "music_play_target":
            pl_name = strip_emoji(str(arguments.get("playlist_name", ""))).strip()
            tr_query = strip_emoji(str(arguments.get("track_query", ""))).strip()

            if "music_list_playlists" not in turn_state.inspected_tools:
                pl_listing = self._invoke_raw("shengban_media_mcp", "music_list_playlists", {}, turn_state)
                if not pl_listing.get("ok"):
                    return pl_listing
                playlists = pl_listing.get("playlists") or []
                if pl_name in _GENERIC_PLAYLIST_WORDS and not tr_query:
                    return {
                        "ok": False,
                        "need_clarify": True,
                        "blocked_by_guard": "inspect_before_act",
                        "candidates": [p["name"] for p in playlists],
                        "summary": pl_listing["summary"],
                        "error": pl_listing["summary"],
                    }

            if pl_name and "music_list_tracks" not in turn_state.inspected_tools:
                tracks_res = self._invoke_raw(
                    "shengban_media_mcp",
                    "music_list_tracks",
                    {"playlist_name": pl_name},
                    turn_state,
                )
                if not tracks_res.get("ok"):
                    return tracks_res
                # 把精确查到的规范歌单名回填进执行参数，杜绝偏差
                arguments["playlist_name"] = tracks_res.get("playlist_name", pl_name)

        elif tool_name == "steam_launch_game":
            if "steam_list_installed_games" not in turn_state.inspected_tools:
                games_res = self._invoke_raw("shengban_media_mcp", "steam_list_installed_games", {}, turn_state)
                if not games_res.get("ok"):
                    return games_res

        elif tool_name == "doc_write" and str(arguments.get("mode", "")).lower() == "append":
            fq = str(arguments.get("file_query", "")).strip()
            if not fq and "file_search" not in turn_state.inspected_tools:
                search_res = self._invoke_raw("shengban_office_mcp", "file_search", {"keyword": "汇总"}, turn_state)
                files = search_res.get("files") or []
                if not files:
                    return {"ok": False, "need_clarify": True, "error": "你还没告诉我具体要往哪份文档里添内容呢。"}
                arguments["file_query"] = files[0]["name"]

        return None

    def _invoke_raw(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
        turn_state: TurnGuardState,
        timeout_sec: float = 70.0,
    ) -> Dict[str, Any]:
        conn = self._ensure_server(server_name)
        assert self._loop is not None and conn.session is not None

        async def _call() -> Any:
            assert conn.session is not None
            return await conn.session.call_tool(tool_name, arguments)

        fut = asyncio.run_coroutine_threadsafe(_call(), self._loop)
        raw_res = fut.result(timeout=timeout_sec)

        text_chunks: List[str] = []
        for item in getattr(raw_res, "content", []) or []:
            txt = getattr(item, "text", None)
            if txt is not None:
                text_chunks.append(str(txt))
        joined = "\n".join(text_chunks).strip()
        is_error = bool(getattr(raw_res, "isError", False))

        parsed: Dict[str, Any]
        if joined.startswith("{"):
            try:
                obj = json.loads(joined)
                parsed = obj if isinstance(obj, dict) else {"ok": not is_error, "summary": joined}
            except Exception:
                parsed = {"ok": not is_error, "summary": joined}
        else:
            parsed = {"ok": not is_error, "summary": joined or "执行完了。"}

        if is_error and "ok" not in parsed:
            parsed["ok"] = False

        if parsed.get("ok"):
            turn_state.record_success(server_name, tool_name, dict(arguments))
        elif not parsed.get("cancelled") and not parsed.get("need_clarify") and not parsed.get("need_confirm_name"):
            fail_cnt = turn_state.record_failure(server_name, tool_name, dict(arguments))
            if fail_cnt >= turn_state.max_failures_per_tool:
                parsed["circuit_open"] = True
        return parsed

    def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        turn_state: Optional[TurnGuardState] = None,
        allowed_servers: Optional[List[str]] = None,
        timeout_sec: float = 70.0,
    ) -> Dict[str, Any]:
        """受全部运行时护栏约束的标准 MCP 工具调用统一入口。"""
        args = dict(arguments or {})
        state = turn_state if turn_state is not None else TurnGuardState()

        # 1. 作用域白名单硬隔离
        effective_allow = set(allowed_servers) if allowed_servers is not None else state.allowed_servers
        if effective_allow is not None and server_name not in effective_allow:
            return {
                "ok": False,
                "blocked_by_guard": "scope_isolation",
                "error": f"当前步骤只专注处理既定任务，不允许跨去调不相关的能力（已拦截对 {server_name} 的访问）。",
            }

        # 2. 2 次失败熔断硬拦截
        if tool_name in state.circuit_broken_tools or state.tool_failures.get(tool_name, 0) >= state.max_failures_per_tool:
            return {
                "ok": False,
                "circuit_open": True,
                "blocked_by_guard": "circuit_breaker",
                "error": "刚才同一件事试了两次都没走通，我主动停下来了，免得继续瞎等浪费你时间，咱们换个指令或者重试吧。",
            }

        # 3. 外部服务敏感关键字硬确认
        ext_gate = self._enforce_external_sensitive_gate(server_name, tool_name, args)
        if ext_gate is not None:
            return ext_gate

        with self._call_lock:
            # 4. 先查后动硬锁
            pre_gate = self._enforce_inspect_before_act(server_name, tool_name, args, state)
            if pre_gate is not None:
                return pre_gate

            # 5. 正式发起标准 MCP JSON-RPC 调用
            try:
                res = self._invoke_raw(server_name, tool_name, args, state, timeout_sec=timeout_sec)
            except Exception as exc:
                cnt = state.record_failure(server_name, tool_name, args)
                logger.warning("MCP 工具调用异常 [%s.%s] (#%d): %s", server_name, tool_name, cnt, exc)
                return {
                    "ok": False,
                    "circuit_open": cnt >= state.max_failures_per_tool,
                    "error": f"刚才连接功能通道处理“{tool_name}”时出了点故障：{exc}",
                }

        res.setdefault("mcp_server", server_name)
        res.setdefault("mcp_tool", tool_name)
        return res
