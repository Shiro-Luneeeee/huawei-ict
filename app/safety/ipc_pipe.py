r"""零端口 Windows 命名管道本地 IPC（\\.\pipe\shengban_local_ipc）。

让 CodeArts CLI 启动的 MCP 工具子进程直接与声伴主程序毫秒级双向通信：
- 推送实时进度报幕（触发呼吸慢震 + 极简阶段播报）
- 触发硬拦截双震敏感确认（子进程阻塞等待主程序按键确认）
- 透传浏览器插件操作指令与本地快照登记
全程不开放任何 TCP/UDP 监听端口，彻底杜绝 Windows 防火墙弹窗干扰。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

import pywintypes
import win32file
import win32pipe

from app.config import PIPE_NAME

logger = logging.getLogger("shengban.ipc")


class NamedPipeServer:
    """运行在主程序内的多线程命名管道服务端。"""

    def __init__(self, handler: Callable[[Dict[str, Any]], Dict[str, Any]], pipe_name: str = PIPE_NAME) -> None:
        self.pipe_name = pipe_name
        self.handler = handler
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, name="shengban-ipc-pipe", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # 触发一次自连唤醒阻塞中的 ConnectNamedPipe
        try:
            call_pipe({"op": "ping"}, timeout_ms=300, pipe_name=self.pipe_name)
        except Exception:
            pass

    def _serve_loop(self) -> None:
        logger.info("零端口本地命名管道已启动: %s", self.pipe_name)
        while not self._stop.is_set():
            handle = None
            try:
                handle = win32pipe.CreateNamedPipe(
                    self.pipe_name,
                    win32pipe.PIPE_ACCESS_DUPLEX,
                    win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_WAIT,
                    win32pipe.PIPE_UNLIMITED_INSTANCES,
                    65536,
                    65536,
                    0,
                    None,
                )
                win32pipe.ConnectNamedPipe(handle, None)
                if self._stop.is_set():
                    win32file.CloseHandle(handle)
                    break
                threading.Thread(
                    target=self._handle_client, args=(handle,), name="shengban-ipc-worker", daemon=True
                ).start()
            except pywintypes.error as exc:
                if handle is not None:
                    try:
                        win32file.CloseHandle(handle)
                    except Exception:
                        pass
                if not self._stop.is_set():
                    logger.debug("命名管道监听重试: %s", exc)

    def _handle_client(self, handle) -> None:
        try:
            chunks = []
            while True:
                hr, data = win32file.ReadFile(handle, 65536)
                chunks.append(data)
                if hr == 0:  # 完整消息读完
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw:
                resp = {"ok": False, "error": "empty request"}
            else:
                req = json.loads(raw)
                if req.get("op") == "ping":
                    resp = {"ok": True, "pong": True}
                else:
                    resp = self.handler(req)
            out = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            win32file.WriteFile(handle, out)
            win32file.FlushFileBuffers(handle)
        except Exception as exc:
            logger.debug("管道请求处理异常: %s", exc)
            try:
                err_out = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                win32file.WriteFile(handle, err_out)
            except Exception:
                pass
        finally:
            try:
                win32pipe.DisconnectNamedPipe(handle)
            except Exception:
                pass
            try:
                win32file.CloseHandle(handle)
            except Exception:
                pass


def call_pipe(payload: Dict[str, Any], timeout_ms: int = 60000, pipe_name: str = PIPE_NAME) -> Dict[str, Any]:
    """供 MCP 子进程向声伴主程序发起同步 RPC 请求（内置毫秒级重试消除连续并发空窗）。"""
    deadline = time.monotonic() + min(timeout_ms / 1000.0, 5.0)
    handle = None
    last_err = None
    while time.monotonic() < deadline:
        try:
            handle = win32file.CreateFile(
                pipe_name,
                win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                0,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )
            break
        except pywintypes.error as exc:
            last_err = exc
            if exc.winerror in (2, 231):  # ERROR_FILE_NOT_FOUND / ERROR_PIPE_BUSY
                try:
                    win32pipe.WaitNamedPipe(pipe_name, 100)
                except pywintypes.error:
                    time.sleep(0.015)
                continue
            raise
    if handle is None:
        raise last_err or RuntimeError("命名管道连接超时")
    try:
        win32pipe.SetNamedPipeHandleState(handle, win32pipe.PIPE_READMODE_MESSAGE, None, None)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        win32file.WriteFile(handle, raw)
        chunks = []
        while True:
            hr, data = win32file.ReadFile(handle, 65536)
            chunks.append(data)
            if hr == 0:
                break
        return json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
    finally:
        win32file.CloseHandle(handle)
