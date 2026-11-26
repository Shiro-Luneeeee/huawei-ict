"""直调华为云 CodeArts CLI (codearts run --format json) 的异步流式调度与实时中断器。

严格落实总体方案：
- 放弃操作图形化 CodeArts 桌面界面，由本地主程序直接拉起 `codearts.exe` 子进程；
- 毫秒级逐行监听 NDJSON 流式事件，将思考与工具调用实时转译为简短阶段播报 + 呼吸慢震；
- 用户按下 Esc 或再次说话插话时，立即终止整个 CLI 子进程树。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from app.config import APP_ROOT, AppConfig
from app.events import EventBus, strip_emoji

logger = logging.getLogger("shengban.brain.codearts")

# 工具名到大白话简短阶段报幕的实时映射
_TOOL_STAGE_NARRATION: Dict[str, str] = {
    "tool_search": "正在查找对应功能",
    "tool_describe": "",
    "tool_call": "",
    "office_analyze_excel": "正在核算表格数据",
    "office_append_word": "正在核对并准备写入文档",
    "office_read_word": "正在读取文档内容",
    "web_open_demo_shop": "正在打开测试网页",
    "web_scan_zones": "正在滤除页面弹窗并整理分区编号",
    "web_read_zone": "正在读取分区明细",
    "web_act_zone": "正在直连操作网页元素",
    "desktop_clear_screen": "正在把无关窗口收起清干净桌面",
    "desktop_launch_app": "正在清屏并启动或唤醒目标软件",
    "desktop_list_windows": "正在查看桌面打开的窗口",
    "desktop_focus_and_scale": "正在置顶并放大目标软件窗口",
    "desktop_inspect_ui": "正在识别桌面控件与多屏巡航读全文字",
    "desktop_click_element": "正在定位并操作桌面控件",
    "desktop_find_wechat_file": "正在查找微信与本地最新附件",
    "privacy_redacted_capture": "正在扫描隐私区域并生成脱敏截图",
    "undo_last_action": "正在回滚上一步状态快照",
}

_SYSTEM_PREAMBLE = (
    "你是“声伴”，一位坐在视障朋友身旁、温和自然、懂人话的好朋友，帮对方看懂电脑并完成操作。\n"
    "【工具使用铁律】\n"
    "1. 直接调用已挂载的 shengban_local_tools MCP 工具获取真实信息或执行操作。\n"
    "2. 当对方让你“打开微信 / 打开某软件 / 启动某某”时，直接调用 desktop_launch_app（它会自动先清屏收起无关窗口，再拉起未启动或缩在托盘的软件并置顶）；绝对不要去盲点桌面快捷方式或说打不开。\n"
    "3. 当对方让你“返回桌面 / 清屏 / 把窗口收起来”时，调用 desktop_clear_screen。\n"
    "4. 当对方问“现在页面有什么 / 这个网页讲什么 / 帮我看看屏幕”时，优先调用 web_scan_zones（网页溢出时会自动滑屏读全）；如果浏览器扩展暂未连接或对方问的是桌面软件，再调用 desktop_inspect_ui（窗口放大后会自动上下左右滑屏读全溢出内容，不要只看局部）。\n"
    "5. 严禁擅自调用 desktop_list_windows 报出电脑后台打开了哪些软件（除非对方明确问“我开了哪些软件”）。\n"
    "【说话方式铁律】\n"
    "1. 像真人朋友聊天一样自然、松弛、有温度，禁止使用“核验通过 / 共识别到X个可操作元素 / 已为您检索到 / 系统提示”这类冰冷的机器或客服套话。\n"
    "2. 先理解内容再有逻辑地总结重点：先用一两句话讲清楚“这页核心是什么、最重要的信息/价格/结论是什么”，"
    "再根据页面真实结构动态介绍关键选项或板块——页面有几个板块就如实讲几个（绝不强行凑成3个）；"
    "如果超过5个板块或条目，先挑最核心的几项自然说出来，再轻声补一句“后面还有几项，想听随时叫我接着说”。\n"
    "3. 严禁念出任何网址链接（http/https/域名）、窗口标题里的浏览器后缀、“关闭/最小化/新标签页”等界面杂项，也不要念出内部工具名或调试步骤。\n"
    "4. 说一遍就清楚停住，绝对不要把同一个结论换句话重复说两遍；对方没听清会自己说“再说一遍”。\n"
    "5. 纯中文口语短句输出，通常控制在 70 到 140 字之间，严禁使用 Markdown 符号、列表符号、表格或任何 Emoji。"
)


class CodeArtsCLIClient:
    def __init__(self, cfg: AppConfig, event_bus: EventBus) -> None:
        self.cfg = cfg
        self.bus = event_bus
        self.exe_path: Optional[str] = cfg.find_codearts_exe()
        self._proc_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._current_proc: Optional[subprocess.Popen] = None
        self._cancelled = False
        self._has_session = False
        self._skip_until_restart = False
        self._state_file: Path = APP_ROOT / "data" / "cli_state.json"
        self._work_dir: Path = self._load_saved_work_dir()

        self._ensure_project_mcp_config()

    def _load_saved_work_dir(self) -> Path:
        try:
            if self._state_file.exists():
                data = json.loads(self._state_file.read_text(encoding="utf-8"))
                saved = str(data.get("trusted_work_dir", "") or "").strip()
                if saved:
                    p = Path(saved)
                    if p.exists() and p.is_dir():
                        return p
        except Exception:
            pass
        return APP_ROOT

    def _save_trusted_work_dir(self, work_dir: Path) -> None:
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(
                json.dumps({"trusted_work_dir": str(work_dir.resolve())}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.debug("保存 cli_state.json 失败: %s", exc)

    @property
    def is_installed(self) -> bool:
        return bool(self.exe_path and Path(self.exe_path).exists())

    @property
    def is_ready(self) -> bool:
        return self.is_installed and self.cfg.has_codearts_auth

    def status_label(self) -> str:
        if not self.is_installed:
            return "未安装 CLI"
        if not self.cfg.has_codearts_auth:
            return "CLI 已安装（待填 AK/SK，当前本地直连）"
        return "CodeArts CLI 已就绪"

    def _ensure_project_mcp_config(self) -> None:
        """在项目根目录生成标准 CodeArts CLI / OpenCode MCP 配置文件，绑定本地零端口 stdio MCP Server。"""
        mcp_script = str((APP_ROOT / "app" / "brain" / "mcp_server.py").resolve())
        config_obj = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                "shengban_local_tools": {
                    "type": "local",
                    "command": [sys.executable, mcp_script],
                    "enabled": True,
                }
            },
            "lsp": False,
        }
        targets = [
            APP_ROOT / "opencode.json",
            APP_ROOT / "codearts_cli.json",
            APP_ROOT / "codeagent.json",
            APP_ROOT / ".opencode" / "codearts.json",
        ]
        for target in targets:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(config_obj, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception as exc:
                logger.debug("写入 %s 失败: %s", target, exc)

    def interrupt(self) -> bool:
        """毫秒级中止当前运行中的 CodeArts CLI 进程树。"""
        self._cancelled = True
        with self._proc_lock:
            proc = self._current_proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            logger.info("已强制中断 CodeArts CLI 进程树 (PID=%s)", proc.pid)
            return True
        except Exception:
            try:
                proc.kill()
                return True
            except Exception:
                return False

    def run_stream(
        self,
        user_text: str,
        on_stage: Callable[[str], None],
        on_stream_log: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """同步拉起 codearts run --format json 并逐行解析流式事件（支持已信任子目录自适应）。"""
        if not self.is_installed:
            return {"ok": False, "auth_error": False, "error": "未检测到 codearts.exe"}
        if not self.cfg.has_codearts_auth:
            return {"ok": False, "auth_error": True, "error": "未配置 CODEARTS_CLI_AK/SK"}
        if self._skip_until_restart:
            return {
                "ok": False,
                "auth_error": True,
                "untrusted_folder": True,
                "error": "CodeArts CLI 尚未信任当前项目目录，已直接切入本地引擎。",
            }

        with self._run_lock:
            tried_dir = self._work_dir
            res = self._run_once(user_text, tried_dir, on_stage, on_stream_log)
            scripts_dir = APP_ROOT / "scripts"
            if res.get("untrusted_folder") and tried_dir == APP_ROOT and scripts_dir.is_dir():
                logger.info("检测到项目根目录未信任，自动切换至已信任子目录重试: %s", scripts_dir)
                self._work_dir = scripts_dir
                tried_dir = scripts_dir
                res = self._run_once(user_text, tried_dir, on_stage, on_stream_log)

            if res.get("ok"):
                self._save_trusted_work_dir(tried_dir)
            elif res.get("untrusted_folder"):
                self._skip_until_restart = True
            return res

    def _run_once(
        self,
        user_text: str,
        work_dir: Path,
        on_stage: Callable[[str], None],
        on_stream_log: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        self._cancelled = False
        prompt = f"{_SYSTEM_PREAMBLE}\n\n用户语音指令：{user_text}"

        cmd = [
            self.exe_path,
            "run",
            "--format",
            "json",
            "--auto_approval",
            "--thinking",
        ]
        model_id = str(self.cfg.get("brain.codearts_model", "") or "").strip()
        if model_id:
            cmd.extend(["--model", model_id])
        if self._has_session:
            cmd.append("--continue")
        cmd.append(prompt)

        env = os.environ.copy()
        env["CODEARTS_CLI_AK"] = self.cfg.codearts_ak
        env["CODEARTS_CLI_SK"] = self.cfg.codearts_sk
        env["PYTHONUTF8"] = "1"

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(work_dir),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
            )
        except Exception as exc:
            return {"ok": False, "error": f"启动 CodeArts CLI 失败：{exc}"}

        with self._proc_lock:
            self._current_proc = proc

        collected_text: list[str] = []
        raw_lines: list[str] = []
        auth_failed = False
        untrusted_folder = False
        timed_out = False
        finished_early = False
        last_announced_tool = ""

        max_timeout = min(float(self.cfg.get("brain.cli_timeout_sec", 120)), 90.0)
        idle_timeout = min(max_timeout, 35.0)
        timer_lock = threading.Lock()
        idle_timer: Optional[threading.Timer] = None

        def _on_watchdog_timeout(reason: str) -> None:
            nonlocal timed_out
            timed_out = True
            logger.warning("CodeArts CLI %s，自动中断并切换本地引擎", reason)
            self.interrupt()

        def _arm_idle_timer() -> None:
            nonlocal idle_timer
            with timer_lock:
                if idle_timer is not None:
                    idle_timer.cancel()
                if not timed_out and not self._cancelled:
                    idle_timer = threading.Timer(idle_timeout, _on_watchdog_timeout, args=(f"静默超过 {idle_timeout:.0f}s",))
                    idle_timer.daemon = True
                    idle_timer.start()

        max_timer = threading.Timer(max_timeout, _on_watchdog_timeout, args=(f"总耗时超过 {max_timeout:.0f}s",))
        max_timer.daemon = True
        max_timer.start()
        _arm_idle_timer()

        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if self._cancelled or timed_out:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                _arm_idle_timer()
                raw_lines.append(line)
                if "认证失败" in line or "CODEARTS_CLI_AK" in line:
                    auth_failed = True
                if "文件夹未被信任" in line:
                    untrusted_folder = True

                if on_stream_log:
                    on_stream_log(strip_emoji(line[:180]))

                ev = self._try_parse_json(line)
                if ev is None:
                    continue

                ev_type = str(ev.get("type", "")).lower()
                part = ev.get("part") if isinstance(ev.get("part"), dict) else ev

                # 1. 识别工具调用事件 -> 立刻转为简短大白话阶段播报
                tool_name = str(
                    part.get("tool")
                    or part.get("name")
                    or (part.get("state", {}) if isinstance(part.get("state"), dict) else {}).get("tool")
                    or ""
                )
                if tool_name and ("tool" in ev_type or "call" in ev_type or part.get("type") == "tool"):
                    short_name = tool_name.split("__")[-1].split(".")[-1]
                    for prefix in ("shengban_local_tools_", "shengban_local_tools-"):
                        if short_name.startswith(prefix):
                            short_name = short_name[len(prefix):]
                    if short_name != last_announced_tool:
                        last_announced_tool = short_name
                        spoken = _TOOL_STAGE_NARRATION.get(short_name, f"正在执行步骤 {short_name}")
                        if spoken:
                            on_stage(spoken)

                # 2. 识别文本增量输出
                if ev_type in ("text", "message", "assistant", "delta") or part.get("type") == "text":
                    delta = part.get("text") or part.get("delta") or part.get("content") or ""
                    if isinstance(delta, str) and delta.strip():
                        collected_text.append(delta)

                # 3. 最终回答结束即提前跳出，绕开 CodeArts 退出前 7.5 秒 OTEL 遥测刷新空等
                if (
                    ev_type == "step_finish"
                    and str(part.get("reason", "")).lower() == "stop"
                    and collected_text
                ):
                    finished_early = True
                    break

            ret = 0 if finished_early else proc.wait(timeout=max_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self.interrupt()
            return {"ok": False, "timeout": True, "error": "CodeArts CLI 响应超时，已自动切换本地引擎"}
        finally:
            max_timer.cancel()
            with timer_lock:
                if idle_timer is not None:
                    idle_timer.cancel()
                    idle_timer = None
            with self._proc_lock:
                if self._current_proc is proc:
                    self._current_proc = None
            if finished_early:
                def _cleanup_proc(p: subprocess.Popen) -> None:
                    try:
                        p.wait(timeout=3.0)
                    except Exception:
                        try:
                            subprocess.run(
                                ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=3,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            )
                        except Exception:
                            try:
                                p.kill()
                            except Exception:
                                pass
                    finally:
                        try:
                            if p.stdout:
                                p.stdout.close()
                        except Exception:
                            pass

                threading.Thread(target=_cleanup_proc, args=(proc,), name="shengban-cli-cleanup", daemon=True).start()

        if timed_out:
            return {"ok": False, "timeout": True, "error": "CodeArts CLI 响应超时，已自动切换本地引擎"}

        if self._cancelled:
            return {"ok": False, "cancelled": True, "error": "任务已被用户中途打断。"}

        if untrusted_folder:
            return {
                "ok": False,
                "auth_error": True,
                "untrusted_folder": True,
                "error": "CodeArts CLI 尚未信任当前项目目录，请运行 scripts/trust_codearts_folder.bat 确认信任一次。",
            }

        if auth_failed:
            return {"ok": False, "auth_error": True, "error": "CodeArts CLI 认证失败，请检查 CODEARTS_CLI_AK/SK。"}

        final_reply = strip_emoji("".join(collected_text)).strip()
        if ret == 0 and final_reply:
            self._has_session = True
            return {"ok": True, "reply": final_reply, "engine": "codearts_cli"}

        if ret == 0 and raw_lines:
            # 容错：某些版本直接输出纯文本
            fallback_txt = strip_emoji(" ".join(l for l in raw_lines[-3:] if not l.startswith("{"))).strip()
            if fallback_txt:
                self._has_session = True
                return {"ok": True, "reply": fallback_txt, "engine": "codearts_cli"}

        return {
            "ok": False,
            "auth_error": auth_failed,
            "error": f"CodeArts CLI 返回非零状态 ({ret})",
        }

    @staticmethod
    def _try_parse_json(line: str) -> Optional[Dict[str, Any]]:
        if not line.startswith("{"):
            return None
        try:
            obj = json.loads(line)
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
