"""直调华为云 CodeArts CLI (热常驻 `codearts serve` HTTP+SSE 优先 + `codearts run` 自动回退)。

核心架构（声伴 v7.0 AI-First）：
- 启动后在后台保持唯一常驻 `codearts serve` 守护进程，全部 5 组 MCP Server 持续热连接在线，彻底消除冷启动与多轮重复握手；
- 每轮对话通过本地 HTTP `/session/{sid}/message` 直达真正的华为云 DeepSeek-V4.1-Flash 大模型，并同步订阅 `/event` SSE 流，
  在模型真实调用每一个工具时毫秒级提取工具名与参数，实时转译为普通人听得懂的动态大白话步骤播报；
- 提示词内置完整 5 组 MCP 的精确工具名与参数速查表，引导模型一步直达 `tool_call(id=..., args=...)`，省去 8~12 秒无效探查；
- 用户按下 Esc 或插话时，立即通过 `/session/{sid}/abort` + 关闭连接毫秒中断，永不卡死。
"""
from __future__ import annotations

import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from app.config import APP_ROOT, AppConfig
from app.events import EventBus, strip_emoji

logger = logging.getLogger("shengban.brain.codearts")

# 工具名到大白话简短阶段报幕的实时映射（绝不含任何专业电脑术语）
_TOOL_STAGE_NARRATION: Dict[str, str] = {
    "tool_search": "",
    "tool_describe": "",
    "tool_call": "",
    "skill": "",
    "file_search": "正去桌面和常用文件夹里帮你找这份文件",
    "excel_inspect": "正在看一眼表格里都有哪几栏",
    "excel_calculate": "正在帮你算表格里的总数",
    "doc_read": "正在帮你看这份文档写了啥",
    "doc_diff": "正在对比两份文档哪里有改动",
    "doc_write": "正在帮你把内容写进文档存好",
    "steam_list_installed_games": "正在看游戏库里装了哪几款游戏",
    "steam_launch_game": "正在帮你打开这款游戏",
    "music_list_playlists": "正在先看一眼本地有哪些歌单",
    "music_list_tracks": "正帮你翻这个歌单里的歌",
    "music_play_target": "正在挑出那首歌准备放起来",
    "media_transport_control": "正在帮你调一下播放状态",
    "web_direct_search": "正在帮你上网查清楚答案",
    "web_fetch_clean_page": "正在把网页上的正文摘出来",
    "novel_search_and_read": "正在去起点帮你搜书找开头",
    "browser_scan_current_page": "正在看一眼浏览器这一页写着啥",
    "browser_open_and_snapshot": "正在打开网页看里面写了什么",
    "browser_act_semantic": "正在帮你点网页上的这个选项",
    "browser_tabs_manage": "正在帮你整理浏览器打开的网页",
    "browser_open_demo_shop": "正在打开无障碍购物测试页面",
    "screen_inspect_current": "正在帮你把现在屏幕上的窗口和内容看全",
    "screen_continue_reading": "正在帮你接着往下念剩下的内容",
    "desktop_clear_screen": "正在先把桌面上挡路的窗口全收起来",
    "desktop_structured_nav": "正在用结构化按键帮你切到目标位置",
    "desktop_inspect_ui": "正在帮你把眼前窗口里的内容看全",
    "desktop_scroll": "正在帮你往下翻翻看后面的内容",
    "desktop_click_element": "正在帮你点这个按钮",
    "desktop_type_text": "正在帮你把字输进去",
    "desktop_press_keys": "正在帮你按一下对应的按键",
    "desktop_focus_and_scale": "正在把这个窗口放到最前面放大看清",
    "desktop_launch_app": "正在帮你把这个软件打开放到最前面",
    "desktop_send_chat_message": "话帮你写好啦，等会儿按回车确认再发",
    "desktop_find_wechat_file": "正去微信附件和常用文件夹里帮你找",
    "wechat_read_messages": "正在打开微信，去左边列表里帮你找聊天记录",
    "music_play_control": "正在打开苹果音乐，帮你去找歌单放歌",
    "notification_list_recent": "正去翻一翻最近收到的新通知",
    "comm_send_message": "话帮你记好啦，等会儿按回车确认再发",
    "app_list_installed_or_running": "正在看电脑上开着和装了哪些软件",
    "app_launch_or_close": "正在帮你打开或关掉对应软件",
    "system_health_and_status": "正在帮你看一眼电脑状态",
    "clipboard_and_reminder": "正在帮你看备忘和剪贴板记录",
    "safety_undo_or_privacy_capture": "正在帮你撤回上一步或做隐私遮挡",
    "audio_file_transcribe": "正在把这段录音转成文字",
    "voice_manage": "正在帮你看或换说话的声音",
}

_MCP_PREFIXES = (
    "shengban_office_mcp_", "shengban_office_mcp-",
    "shengban_media_mcp_", "shengban_media_mcp-",
    "shengban_web_mcp_", "shengban_web_mcp-",
    "shengban_comm_mcp_", "shengban_comm_mcp-",
    "shengban_desktop_mcp_", "shengban_desktop_mcp-",
    "shengban_local_tools_", "shengban_local_tools-",
)


def extract_short_tool_name(raw_name: str) -> str:
    short = str(raw_name or "").strip().split("__")[-1].split(".")[-1]
    for prefix in _MCP_PREFIXES:
        if short.startswith(prefix):
            short = short[len(prefix):]
    return short


def narrate_tool_step(tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """根据真实工具名与参数生成一句话零黑话动态步骤汇报。"""
    short = extract_short_tool_name(tool_name)
    a = args if isinstance(args, dict) else {}

    if short == "desktop_clear_screen":
        return "正在先把桌面上挡路的窗口全部收起来。"
    if short == "desktop_structured_nav":
        act = str(a.get("action") or "").lower()
        tgt = strip_emoji(str(a.get("target_text") or "")).strip()
        if act == "jump_bottom":
            return "正在用键盘直接翻到列表最底下。"
        if act == "search" and tgt:
            return f"正在窗口搜索框里帮你搜“{tgt}”。"
        if tgt:
            return f"正在用按键把焦点切到“{tgt}”。"
        return "正在用按键切换焦点定位目标。"
    if short == "desktop_launch_app":
        app_q = strip_emoji(str(a.get("app_query") or "")).strip()
        return f"正在帮你把{app_q}打开放到最前面。" if app_q else "正在帮你把这个软件打开放到最前面。"
    if short == "wechat_read_messages":
        who = strip_emoji(str(a.get("contact_query") or "")).strip()
        return f"正在打开微信，去左边列表里找你和{who}的聊天记录。" if who else "正在打开微信帮你翻聊天记录。"
    if short == "music_play_control":
        pl = strip_emoji(str(a.get("playlist_query") or "")).strip()
        song = strip_emoji(str(a.get("song_query") or "")).strip()
        pos = str(a.get("position") or "").strip().lower()
        pos_cn = "最后一首歌" if pos in ("last", "bottom", "end", "-1") else ("第一首歌" if pos in ("first", "top", "1") else "")
        if pl and pos_cn:
            return f"正在打开苹果音乐，去{pl}歌单里找{pos_cn}。"
        if pl:
            return f"正在打开苹果音乐，帮你找{pl}歌单。"
        if song:
            return f"正在打开苹果音乐，帮你找这首歌放起来。"
        return "正在打开苹果音乐帮你点歌。"
    if short == "screen_inspect_current":
        hint = strip_emoji(str(a.get("target_hint") or "")).strip()
        if "桌面" in hint:
            return "正在把电脑桌面上放着的文件和图标看全。"
        if "浏览器" in hint or "网页" in hint:
            return "正在把浏览器里这一页的内容从头到尾看全。"
        return "正在帮你把现在屏幕上开着的窗口和里面的内容看全。"
    if short == "novel_search_and_read":
        bk = strip_emoji(str(a.get("book_name") or "")).strip()
        return f"正在去起点帮你找《{bk}》的开头。" if bk else "正在去起点帮你搜书找开头。"
    if short == "excel_calculate":
        cat = strip_emoji(str(a.get("category_filter") or "")).strip()
        return f"正在帮你算表格里的{cat or '金额'}总数。"
    if short == "doc_write":
        mode = str(a.get("mode") or "create").lower()
        return "正在准备把内容添进文档末尾存好。" if mode == "append" else "正在帮你排版写进文档存到桌面。"
    if short == "app_launch_or_close":
        act = str(a.get("action") or "").lower()
        app_n = strip_emoji(str(a.get("app_name") or "")).strip()
        if act == "clear_screen":
            return "正在先把桌面上挡路的窗口收起来。"
        if act == "close" and app_n:
            return f"正在帮你把{app_n}关掉。"
        if app_n:
            return f"正在帮你打开{app_n}。"

    base = _TOOL_STAGE_NARRATION.get(short, "")
    return f"{base}。" if base and not base.endswith(("。", "！", "？")) else base


def narrate_service_op(service_op: str, args: Optional[Dict[str, Any]] = None) -> str:
    """供主程序命名管道在 MCP 工具真实开工那一毫秒生成动态大白话报幕。"""
    op_to_tool = {
        "desktop.clear_screen": "desktop_clear_screen",
        "desktop.structured_nav": "desktop_structured_nav",
        "desktop.launch_app": "desktop_launch_app",
        "desktop.wechat_read_messages": "wechat_read_messages",
        "desktop.music_play_control": "music_play_control",
        "desktop.inspect_current_screen": "screen_inspect_current",
        "desktop.inspect_ui": "desktop_inspect_ui",
        "desktop.find_wechat_file": "desktop_find_wechat_file",
        "desktop.send_chat_message": "desktop_send_chat_message",
        "media.steam_list": "steam_list_installed_games",
        "media.steam_launch": "steam_launch_game",
        "office.file_search": "file_search",
        "office.excel_calculate": "excel_calculate",
        "office.doc_read": "doc_read",
        "office.doc_diff": "doc_diff",
        "office.doc_write": "doc_write",
        "web.direct_search": "web_direct_search",
        "web.novel_read": "novel_search_and_read",
        "web.open_and_snapshot": "browser_open_and_snapshot",
        "comm.notifications": "notification_list_recent",
        "comm.app_control": "app_launch_or_close",
        "comm.send_message": "comm_send_message",
    }
    tool = op_to_tool.get(service_op, "")
    return narrate_tool_step(tool, args) if tool else ""


_SYSTEM_PREAMBLE = (
    "你是“声伴”，一位坐在完全不懂电脑知识的盲人好朋友身旁、说话温柔自然、头脑机灵又绝对诚实的生活搭档。\n"
    "【说话像身边真人朋友——最高铁律】\n"
    "1. 绝不说任何专业电脑术语：禁止出现 cmd、命令行、终端、PowerShell、文件资源管理器、Explorer、MCP、skill、stdio、JSON、UIA、OCR、DOM、vdf、acf、SQLite、Toast、Playwright、tool_call、PID、句柄、路径、C盘反斜杠、__pycache__、.py、.json、.bat、.exe、扩展程序、核验通过 等词。\n"
    "2. 电脑事物一律翻成生活大白话：\n"
    "   - 运行声伴的黑窗 → “运行声伴的黑色小窗口”（顺口提一句平时不用管它）；\n"
    "   - 看文件的窗口 → “看文件的窗口”，左侧叫“左边那一排常用的地方”，中间叫“中间现在打开的是‘某某’文件夹”（只挑普通人关心的文件夹和文档，略过代码缓存杂项）。\n"
    "3. 绝对诚实、绝不造假敷衍、纠错必讲三件事：\n"
    "   - 工具返回 ok=false、没打开软件、微信停在扫码登录页、歌单没找到或音乐没真正响起时，**绝不允许谎称已经办成或编造歌名/聊天内容**！\n"
    "   - **收到用户纠错（如“错了/不对/不是这首/放错了/没干好”）时，必须立刻停下错误动作，用普通人听得懂的大白话依次讲清三件事：① 刚才哪里没干好；② 原因是什么；③ 接下来准备怎么改**，严禁继续死滚盲点当犟驴！\n"
    "   - 用户有多步要求（例如“全部清掉。打开微信，帮我看一下我和颜社的聊天记录讲什么”）时，必须按顺序每一步都真正调用工具落实，绝不漏掉前面或后面的步骤！\n"
    "4. **四级降级操作铁律（视觉把握全局，像素点击排最后！）**：\n"
    "   - 👀 视觉截屏与看屏只用来**看清全局和核验结果**（如 `screen_inspect_current`）；\n"
    "   - 🥇 **第 1 顺位（纯协议/MCP直达）**：查 Steam、算表格写文档、搜网页读小说、查通知、音控/查正在放什么歌、直达单曲链接；\n"
    "   - 🥈 **第 2 顺位（无障碍结构化控件）**：优先用目标级工具或 `desktop_structured_nav(select/invoke/jump_bottom)` 通过控件本身选中和滚动；\n"
    "   - 🥉 **第 3 顺位（键盘焦点切换）**：用 `desktop_structured_nav(tab_find/jump_bottom/search)` 配合 `Tab/方向键/End/PageDown/Ctrl+F` 定位并按回车；\n"
    "   - 🆘 **第 4 顺位（最后保底）**：只有在前面三级全无效时才允许用 `desktop_click_element`/`desktop_scroll`，且严禁连续瞎滚超过 2 次，走不通立刻停手用大白话告诉用户原因！\n"
    "5. 缺关键信息必温柔追问；回答控制在 2 到 5 句顺口大白话，绝不分点写“1. 2. 3.”。\n\n"
    "【工具直达速查（若环境提供 tool_call，请直接调用 `tool_call(id=下面完整ID, args={...})`，无需浪费时间先查 tool_search / tool_describe / skill）】\n"
    "- 👀 看当前屏幕/桌面/文件窗口/网页全局：`shengban_desktop_mcp_screen_inspect_current` args: `{\"target_hint\": \"\", \"sweep_scroll\": true}`（用户明确说桌面传\"桌面\"，明确说浏览器传\"浏览器\"，否则留空看全所有窗口）\n"
    "- 接着往下念剩余内容：`shengban_desktop_mcp_screen_continue_reading` args: `{}`\n"
    "- 全部清掉/一键清屏：`shengban_desktop_mcp_desktop_clear_screen` args: `{}`\n"
    "- 打开或唤醒任意软件（微信/苹果音乐/记事本/设置等）：`shengban_desktop_mcp_desktop_launch_app` args: `{\"app_query\": \"微信\", \"clear_screen\": true}`\n"
    "- 关闭指定软件：`shengban_comm_mcp_app_launch_or_close` args: `{\"app_name\": \"软件名\", \"action\": \"close\"}`\n"
    "- 打开微信看和某人的真实聊天记录（绝不拿系统通知敷衍！）：`shengban_desktop_mcp_wechat_read_messages` args: `{\"contact_query\": \"对方名字\"}`\n"
    "- 查系统新消息通知（仅用户问有没有新通知/新消息时用）：`shengban_comm_mcp_notification_list_recent` args: `{\"app_filter\": \"\", \"sender_filter\": \"\", \"limit\": 10}`\n"
    "- 微信/QQ发消息（发前双震确认）：`shengban_desktop_mcp_desktop_send_chat_message` args: `{\"recipient\": \"...\", \"message_text\": \"...\"}`\n"
    "- 飞书/钉钉发消息（发前双震确认）：`shengban_comm_mcp_comm_send_message` args: `{\"channel\": \"feishu\", \"recipient\": \"...\", \"message_text\": \"...\"}`\n"
    "- 苹果音乐点歌单/最后一首/播指定歌名（内置四级降级：协议直达→UIA控件→键盘End/PageDown到底→真声核验，禁止自己在外面手动连滚！）：`shengban_desktop_mcp_music_play_control` args: `{\"goal\": \"\", \"playlist_query\": \"歌单名\", \"song_query\": \"\", \"position\": \"last或first或空\"}`\n"
    "- 切歌/暂停/继续/音量/查正在放什么歌：`shengban_media_mcp_media_transport_control` args: `{\"action\": \"status|play|pause|next|prev|volume_up|volume_down|mute|set_volume\"}`\n"
    "- 毫秒查 Steam 游戏库：`shengban_media_mcp_steam_list_installed_games` args: `{}`；启动游戏：`shengban_media_mcp_steam_launch_game` args: `{\"appid_or_name\": \"...\"}`\n"
    "- 搜文件：`shengban_office_mcp_file_search` args: `{\"keyword\": \"...\", \"search_content\": true}`；找微信附件：`shengban_desktop_mcp_desktop_find_wechat_file` args: `{\"keyword\": \"报名表\", \"copy_to_desktop\": true}`\n"
    "- 算表格：`shengban_office_mcp_excel_inspect` & `shengban_office_mcp_excel_calculate` args: `{\"file_query\": \"报销表\", \"target_column\": \"金额\", \"category_filter\": \"差旅费\"}`\n"
    "- 读/对比/写 Word：`shengban_office_mcp_doc_read`、`shengban_office_mcp_doc_diff`、`shengban_office_mcp_doc_write` args: `{\"mode\": \"create或append\", \"title\": \"...\", \"content\": \"...\", \"file_query\": \"...\", \"filename\": \"...\", \"save_dir\": \"desktop\"}`\n"
    "- 联网问答查资料：`shengban_web_mcp_web_direct_search` args: `{\"query\": \"...\"}`\n"
    "- 起点小说搜书读第一章：`shengban_web_mcp_novel_search_and_read` args: `{\"book_name\": \"...\", \"chapter_query\": \"第一章\"}`\n"
    "- 打开网页/扫网页/点网页/管标签：`shengban_web_mcp_browser_open_and_snapshot`、`browser_scan_current_page`、`browser_act_semantic`、`browser_tabs_manage`\n"
    "- 查时间/电量/网络/清理卡死：`shengban_comm_mcp_system_health_and_status` args: `{\"check_type\": \"summary|time|battery|network|kill_hung|lock\"}`\n"
    "- 剪贴板/提醒/连招：`shengban_comm_mcp_clipboard_and_reminder`；撤回/隐私打码：`shengban_comm_mcp_safety_undo_or_privacy_capture`；换声音：`shengban_comm_mcp_voice_manage`\n"
    "- 🥈🥉 第2/3顺位结构化按钮与键盘Tab焦点导航：`shengban_desktop_mcp_desktop_structured_nav` args: `{\"app_query\": \"\", \"action\": \"read_focus|select|invoke|tab_find|jump_bottom|jump_top|search\", \"target_text\": \"\", \"region\": \"any|left|main\"}`\n"
    "- 🆘 第4顺位最后保底像素微操（前三级不通才用，绝不连续手滚）：`shengban_desktop_mcp_desktop_inspect_ui`、`desktop_click_element`、`desktop_type_text`、`desktop_press_keys`、`desktop_scroll`、`desktop_focus_and_scale`"
)

_CONTINUE_REMINDER = (
    "（继续声伴自然聊天：严守四级顺位——视觉看全局、MCP/协议优先、其次结构化控件与键盘Tab/End焦点导航、最后才像素点击；放苹果音乐统一用 `shengban_desktop_mcp_music_play_control` 严禁手滚死循环；遇纠错先说清哪没干好、什么原因、下一步怎么干；零电脑黑话。）"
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
        self._heartbeat_cb: Optional[Callable[[], None]] = None
        self._session_turns: int = 0

        # 热常驻 codearts serve 守护服务与持久化 HTTP 会话
        self._serve_proc: Optional[subprocess.Popen] = None
        self._serve_port: int = int(cfg.get("brain.serve_port", 18771))
        self._serve_lock = threading.Lock()
        self._serve_disabled: bool = not bool(cfg.get("brain.use_serve_daemon", True))
        self._http_session_id: Optional[str] = None
        self._http_session_turns: int = 0
        self._active_http_client: Optional[httpx.Client] = None
        self._active_http_sid: Optional[str] = None
        self._known_http_sids: set[str] = set()

        # 始终保持全部 5 组 MCP Server 同时挂载在 opencode.json，绝不因局部裁剪导致跨步指令变瞎
        self._ensure_project_mcp_config(enabled_servers=None, enable_skill=True)

    @staticmethod
    def _is_port_open(port: int, host: str = "127.0.0.1") -> bool:
        try:
            with socket.create_connection((host, port), timeout=0.30):
                return True
        except Exception:
            return False

    def _parse_model_pair(self) -> Dict[str, str]:
        raw = str(self.cfg.get("brain.codearts_model", "huaweicloud-maas/deepseek-v4.1-flash-1017") or "").strip()
        if "/" in raw:
            prov, mid = raw.split("/", 1)
            return {"providerID": prov.strip(), "modelID": mid.strip()}
        return {"providerID": "huaweicloud-maas", "modelID": raw or "deepseek-v4.1-flash-1017"}

    def _build_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        env["CODEARTS_CLI_AK"] = self.cfg.codearts_ak
        env["CODEARTS_CLI_SK"] = self.cfg.codearts_sk
        env["PYTHONUTF8"] = "1"
        no_proxy_val = ".myhuaweicloud.com,.huaweicloud.com,localhost,127.0.0.1"
        existing_np = env.get("NO_PROXY") or env.get("no_proxy") or ""
        env["NO_PROXY"] = f"{existing_np},{no_proxy_val}".strip(",")
        env["no_proxy"] = env["NO_PROXY"]
        return env

    def start_daemon_async(self) -> None:
        """在后台预启动热常驻 codearts serve（挂载全部 5 组 MCP Server），开机 3 秒内热备就绪。"""
        if self._serve_disabled or not self.is_ready:
            return
        threading.Thread(
            target=self._ensure_daemon_server,
            name="shengban-codearts-serve",
            daemon=True,
        ).start()

    def _cleanup_stale_port_daemon(self) -> None:
        """若上一次直接点 X 关窗留下了占用同一端口的陈旧 codearts serve 孤儿进程，启动新主程序时自动清理刷新，确保挂载最新 MCP 工具。"""
        if not self._is_port_open(self._serve_port):
            return
        try:
            ps_cmd = (
                f"Get-CimInstance Win32_Process -Filter \"Name='codearts.exe'\" "
                f"| Where-Object {{ $_.CommandLine -like '*--port {self._serve_port}*' }} "
                f"| ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            time.sleep(0.35)
        except Exception:
            pass

    def _ensure_daemon_server(self, wait_sec: float = 14.0) -> Optional[str]:
        if self._serve_disabled or not self.is_ready:
            return None
        url = f"http://127.0.0.1:{self._serve_port}"
        if self._serve_proc is not None and self._serve_proc.poll() is None and self._is_port_open(self._serve_port):
            return url
        with self._serve_lock:
            if self._serve_proc is not None and self._serve_proc.poll() is None and self._is_port_open(self._serve_port):
                return url
            # 若本实例尚未拉起守护进程却已有旧进程占着端口，先清理陈旧孤儿再起全新的热大脑
            if self._serve_proc is None and self._is_port_open(self._serve_port):
                self._cleanup_stale_port_daemon()
            # 确保全量 5 组 MCP 配置文件最新，且优先在已信任目录启动
            self._ensure_project_mcp_config(enabled_servers=None, enable_skill=True)
            serve_dir = self._work_dir
            scripts_dir = APP_ROOT / "scripts"
            if serve_dir == APP_ROOT and scripts_dir.is_dir():
                serve_dir = scripts_dir
            cmd = [
                self.exe_path,
                "serve",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(self._serve_port),
            ]
            t0 = time.monotonic()
            try:
                self._serve_proc = subprocess.Popen(
                    cmd,
                    cwd=str(serve_dir),
                    env=self._build_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception as exc:
                logger.warning("启动 codearts serve 热常驻守护失败: %s", exc)
                return None

            deadline = time.monotonic() + wait_sec
            while time.monotonic() < deadline:
                if self._is_port_open(self._serve_port):
                    self._work_dir = serve_dir
                    self._save_trusted_work_dir(serve_dir)
                    # 检查一次 MCP 握手状态（非阻塞短超时）
                    mcp_cnt = 0
                    try:
                        with httpx.Client(timeout=4.0, trust_env=False) as hc:
                            rm = hc.get(f"{url}/mcp")
                            if rm.status_code == 200:
                                mdata = rm.json()
                                if isinstance(mdata, dict):
                                    mcp_cnt = sum(
                                        1 for v in mdata.values()
                                        if isinstance(v, dict) and v.get("status") == "connected"
                                    )
                    except Exception:
                        pass
                    logger.info(
                        "CodeArts CLI 热常驻大脑已就绪: %s (耗时=%.2fs, 已连接 MCP=%d)",
                        url, time.monotonic() - t0, mcp_cnt,
                    )
                    return url
                if self._serve_proc and self._serve_proc.poll() is not None:
                    logger.warning("codearts serve 提前退出 (rc=%s)", self._serve_proc.returncode)
                    break
                time.sleep(0.20)
        return url if self._is_port_open(self._serve_port) else None

    def stop_daemon(self) -> None:
        self._http_session_id = None
        self._http_session_turns = 0
        with self._serve_lock:
            proc = self._serve_proc
            self._serve_proc = None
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

    def reset_session(self) -> None:
        """清空当前云端对话会话，下一轮自动新开干净会话。"""
        self._http_session_id = None
        self._http_session_turns = 0
        self._has_session = False
        self._session_turns = 0

    def touch_heartbeat(self) -> None:
        """供本地 MCP 工具在干活期间实时给 CLI 静默看门狗续命，彻底杜绝干活中途被误掐断！"""
        cb = self._heartbeat_cb
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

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
        scripts_dir = APP_ROOT / "scripts"
        if scripts_dir.is_dir():
            return scripts_dir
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
            return "未找到 CodeArts CLI（当前使用本地任务模式）"
        if not self.cfg.has_codearts_auth:
            return "CLI 已安装（待填 AK/SK，当前本地直连）"
        if not self._serve_disabled and self._is_port_open(self._serve_port):
            return "华为云热大脑已就绪"
        return "CodeArts CLI 已就绪"

    def _ensure_project_mcp_config(
        self,
        enabled_servers: Optional[list[str]] = None,
        mcp_entries: Optional[Dict[str, Any]] = None,
        enable_skill: bool = True,
    ) -> None:
        """在项目根目录与 scripts 子目录写入全量 5 组 MCP 与真实 Skill 配置。"""
        if mcp_entries is None:
            allow_set = set(enabled_servers) if enabled_servers is not None else None
            srv_dir = APP_ROOT / "app" / "mcp_servers"
            default_map = {
                "shengban_office_mcp": str((srv_dir / "office_files_mcp.py").resolve()),
                "shengban_media_mcp": str((srv_dir / "media_game_mcp.py").resolve()),
                "shengban_web_mcp": str((srv_dir / "web_research_mcp.py").resolve()),
                "shengban_comm_mcp": str((srv_dir / "comm_system_mcp.py").resolve()),
                "shengban_desktop_mcp": str((srv_dir / "desktop_vision_mcp.py").resolve()),
            }
            mcp_entries = {
                name: {
                    "type": "local",
                    "command": [sys.executable, script_path],
                    "enabled": True if allow_set is None else (name in allow_set),
                }
                for name, script_path in default_map.items()
            }

        # 彻底封禁 CodeArts CLI 内置的全部 70+ 项开发/代码评审/鸿蒙调试杂项工具（根治模型抽风乱调 split-review-report 等！）
        deny_builtin_names = (
            "invalid", "question", "bash", "read", "glob", "grep", "edit", "write", "task",
            "webfetch", "todowrite", "todoread", "list", "websearch", "codesearch",
            "apply_patch", "analyzeImage", "CodeSemanticSearch", "deleteFile",
            "listSkills", "skills_list", "skill_view", "skill_manage",
            "kill_shell", "list_shell", "send-message", "background-task", "background-output",
            "get-team-contact", "get-my-task", "read-team-task", "write-team-task",
            "claim-task", "finish-task", "publish-task", "update-team-task", "wait", "get-team-setup",
            "split-codefix-report", "split-review-report", "get-code-convention", "repo-task",
            "code-review-task", "merge-review-findings", "security_audit", "security_scan",
            "update-goal", "get-goal", "experience_retrieve", "validate-rules", "extract-text",
            "sanitize-rules", "show-rules", "disable-rules", "get-step-prompt",
            "get-workspace", "get-outputdir", "get-ruleset", "get-currentdir", "get-skillid",
            "package-skill-directory", "generate-skill", "validate-skill-md", "verify-package-tool",
            "retrieveLogRanges", "extractJacocoTrace",
            "hmosBuild", "hmosRun", "hmosDeviceUI", "hmosDevice", "hmosStepsTest",
            "hmosTestLedger", "hmosGeomCompare", "hmosPixelProbe",
            "cronCreate", "cronDelete", "cronList", "Knowledge",
        )
        deny_coding_tools = {k: "deny" for k in deny_builtin_names}
        tools_map = {k: False for k in deny_builtin_names}
        tools_map["skill"] = bool(enable_skill)
        perm_map = dict(deny_coding_tools)
        perm_map["skill"] = "allow" if enable_skill else "deny"

        agent_perm = {
            "*": "allow",
            "skill": {"*": "allow" if enable_skill else "deny"},
        }
        for k in deny_builtin_names:
            agent_perm[k] = "deny"

        config_obj = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": mcp_entries,
            "lsp": False,
            "tools": tools_map,
            "permission": perm_map,
            "agent": {
                "build": {
                    "mode": "primary",
                    "permission": agent_perm,
                }
            },
        }
        bases = [APP_ROOT, APP_ROOT / "scripts"]
        for base in bases:
            if not base.exists():
                continue
            for rel in ("opencode.json", "codearts_cli.json", "codeagent.json", ".opencode/codearts.json"):
                target = base / rel
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(json.dumps(config_obj, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception as exc:
                    logger.debug("写入 %s 失败: %s", target, exc)

    def _abort_all_http_sessions(self) -> bool:
        """向热常驻 codearts serve 上全部活跃/历史会话发 /abort，彻底掐死后台幽灵任务！"""
        aborted = False
        sids = set(self._known_http_sids)
        if self._active_http_sid:
            sids.add(self._active_http_sid)
        if self._http_session_id:
            sids.add(self._http_session_id)
        if not sids or not self._is_port_open(self._serve_port):
            return False
        try:
            with httpx.Client(timeout=1.5, trust_env=False) as ac:
                for sid in list(sids):
                    try:
                        ac.post(f"http://127.0.0.1:{self._serve_port}/session/{sid}/abort")
                        aborted = True
                    except Exception:
                        pass
        except Exception:
            pass
        return aborted

    def interrupt(self) -> bool:
        """毫秒级中止当前运行中的热大脑全部会话与 CLI 进程树，绝不留后台幽灵任务抢鼠标！"""
        self._cancelled = True
        aborted = self._abort_all_http_sessions()

        # 关闭在途 HTTP 连接
        client = self._active_http_client
        if client is not None:
            try:
                client.close()
                aborted = True
            except Exception:
                pass

        # 2. 中断回退模式下的子进程树
        with self._proc_lock:
            proc = self._current_proc
        if proc is not None and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                logger.info("已强制中断 CodeArts CLI 进程树 (PID=%s)", proc.pid)
                aborted = True
            except Exception:
                try:
                    proc.kill()
                    aborted = True
                except Exception:
                    pass
        return aborted

    def run_stream(
        self,
        user_text: str,
        on_stage: Callable[[str], None],
        on_stream_log: Optional[Callable[[str], None]] = None,
        on_step_speech: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        """优先直连热常驻 `codearts serve` HTTP+SSE 大脑；仅在热服务不可用时无缝回退 `codearts run`。"""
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
            self._cancelled = False

            # 首选通道：热常驻 HTTP+SSE 持久化大脑（5 组 MCP 常驻连接，零进程冷启动！）
            if not self._serve_disabled:
                http_res = self._run_via_serve_http(user_text, on_stage, on_stream_log, on_step_speech)
                if http_res is not None:
                    # 关键防犟驴规则：被用户打断或单轮超时绝不暗中回退再重跑一遍！
                    if http_res.get("ok") or http_res.get("cancelled") or http_res.get("timeout"):
                        return http_res
                    logger.warning("热常驻大脑本次异常，自动回退直连进程模式: %s", http_res.get("error", ""))

            # 回退通道：标准 `codearts run --format json`
            tried_dir = self._work_dir
            res = self._run_once(user_text, tried_dir, on_stage, on_stream_log, on_step_speech)
            scripts_dir = APP_ROOT / "scripts"
            if res.get("untrusted_folder") and tried_dir == APP_ROOT and scripts_dir.is_dir():
                logger.info("检测到项目根目录未信任，自动切换至已信任子目录重试: %s", scripts_dir)
                self._work_dir = scripts_dir
                tried_dir = scripts_dir
                res = self._run_once(user_text, tried_dir, on_stage, on_stream_log, on_step_speech)

            if res.get("ok"):
                self._save_trusted_work_dir(tried_dir)
            elif res.get("untrusted_folder"):
                self._skip_until_restart = True
            return res

    def _run_via_serve_http(
        self,
        user_text: str,
        on_stage: Callable[[str], None],
        on_stream_log: Optional[Callable[[str], None]] = None,
        on_step_speech: Optional[Callable[[str], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """通过本地常驻 `codearts serve` HTTP API + SSE 事件流直调真正的华为云大模型与 5 组 MCP。"""
        base_url = self._ensure_daemon_server(wait_sec=14.0)
        if not base_url:
            return None

        max_timeout = min(float(self.cfg.get("brain.cli_timeout_sec", 120)), 180.0)
        client = httpx.Client(timeout=max_timeout, trust_env=False)
        self._active_http_client = client
        sse_stop = threading.Event()
        sse_client_holder: List[Optional[httpx.Client]] = [None]
        tools_invoked: List[str] = []

        try:
            # 1. 复用持久化热会话（满 14 轮自动刷新防上下文膨胀）
            if not self._http_session_id or self._http_session_turns >= 14:
                rs = client.post(f"{base_url}/session", json={"title": "shengban-brain"}, timeout=6.0)
                if rs.status_code != 200:
                    return None
                self._http_session_id = str(rs.json().get("id") or "")
                self._http_session_turns = 0
            sid = self._http_session_id
            if not sid:
                return None
            self._known_http_sids.add(sid)
            self._active_http_sid = sid

            if self._http_session_turns == 0:
                prompt = f"{_SYSTEM_PREAMBLE}\n\n用户指令：{user_text}"
            else:
                prompt = f"{_CONTINUE_REMINDER}\n用户指令：{user_text}"

            # 2. 启动后台 SSE 流监听器：捕捉每一个真实工具调用，立刻向用户播报零黑话动态步骤进展！
            announced_calls: set[str] = set()
            last_sse_step: List[Any] = ["", 0.0]

            def _sse_listener() -> None:
                try:
                    sc = httpx.Client(timeout=None, trust_env=False)
                    sse_client_holder[0] = sc
                    with sc.stream("GET", f"{base_url}/event") as resp:
                        for raw_line in resp.iter_lines():
                            if sse_stop.is_set() or self._cancelled:
                                break
                            if not raw_line.startswith("data:"):
                                continue
                            payload_str = raw_line[5:].strip()
                            if not payload_str or not payload_str.startswith("{"):
                                continue
                            try:
                                ev = json.loads(payload_str)
                            except Exception:
                                continue
                            props = ev.get("properties") if isinstance(ev.get("properties"), dict) else {}
                            if props.get("sessionID") and props.get("sessionID") != sid:
                                continue
                            part = props.get("part") if isinstance(props.get("part"), dict) else {}
                            if not part:
                                continue
                            self.touch_heartbeat()

                            if part.get("type") == "tool":
                                st = part.get("state") if isinstance(part.get("state"), dict) else {}
                                status = str(st.get("status") or "").lower()
                                raw_tool = str(part.get("tool") or "")
                                inp = st.get("input") if isinstance(st.get("input"), dict) else {}

                                # 识别 tool_call 包装的真实工具名与参数，或直接命中的 MCP 工具名
                                real_tool = raw_tool
                                real_args = inp
                                if raw_tool == "tool_call" and inp.get("id"):
                                    real_tool = str(inp.get("id") or "")
                                    real_args = inp.get("args") if isinstance(inp.get("args"), dict) else {}

                                short = extract_short_tool_name(real_tool)
                                call_key = f"{part.get('callID', '')}:{short}"
                                if status == "running" and short and short not in ("tool_search", "tool_describe", "tool_call", "skill"):
                                    if call_key not in announced_calls:
                                        announced_calls.add(call_key)
                                        if not tools_invoked or tools_invoked[-1] != short:
                                            tools_invoked.append(short)
                                        step_msg = narrate_tool_step(short, real_args)
                                        now_ts = time.monotonic()
                                        if step_msg and not (step_msg == last_sse_step[0] and (now_ts - last_sse_step[1]) < 4.0):
                                            last_sse_step[0] = step_msg
                                            last_sse_step[1] = now_ts
                                            on_stage(step_msg)
                                            if on_step_speech:
                                                on_step_speech(step_msg)
                                        if on_stream_log:
                                            on_stream_log(f"AI 正在执行：{short}")
                except Exception:
                    pass
                finally:
                    sc = sse_client_holder[0]
                    sse_client_holder[0] = None
                    if sc is not None:
                        try:
                            sc.close()
                        except Exception:
                            pass

            sse_thread = threading.Thread(target=_sse_listener, name="shengban-brain-sse", daemon=True)
            sse_thread.start()
            time.sleep(0.08)

            # 3. 发起同步推理与多步工具执行请求
            t0 = time.monotonic()
            rm = client.post(
                f"{base_url}/session/{sid}/message",
                json={
                    "model": self._parse_model_pair(),
                    "parts": [{"type": "text", "text": prompt}],
                },
                timeout=max_timeout,
            )
            dt = time.monotonic() - t0
            if self._cancelled:
                return {"ok": False, "cancelled": True, "error": "任务已被用户中途打断。"}
            if rm.status_code != 200:
                self._http_session_id = None
                return {"ok": False, "error": f"热大脑返回状态码 {rm.status_code}"}

            data = rm.json() if rm.text else {}
            parts = data.get("parts") or []
            text_chunks: List[str] = []
            for pt in parts:
                if not isinstance(pt, dict):
                    continue
                if pt.get("type") == "text" and pt.get("text"):
                    text_chunks.append(str(pt["text"]))
                elif pt.get("type") == "tool" and pt.get("tool"):
                    st = pt.get("state") if isinstance(pt.get("state"), dict) else {}
                    inp = st.get("input") if isinstance(st.get("input"), dict) else {}
                    tname = str(inp.get("id") or pt.get("tool") or "")
                    short = extract_short_tool_name(tname)
                    if short and short not in ("tool_search", "tool_describe", "tool_call", "skill") and short not in tools_invoked:
                        tools_invoked.append(short)

            final_reply = strip_emoji("".join(text_chunks)).strip()
            _INTERNAL_LEAK_HINTS = ("死循环", "空的 skill", "空的`skill`", "工具已被锁定", "tool_call", "doom loop", "skill 调用")
            if final_reply and any(k.lower() in final_reply.lower() for k in _INTERNAL_LEAK_HINTS):
                logger.warning("热大脑输出疑似内部调试语句，已自动重置会话")
                self.reset_session()
                return {"ok": False, "error": "我刚才反应有点打结，已经换通道接着帮你办。"}

            if final_reply:
                self._http_session_turns += 1
                logger.info("华为云热大脑完成回复 (耗时=%.2fs, 工具=%s, 字数=%d)", dt, tools_invoked, len(final_reply))
                return {
                    "ok": True,
                    "reply": final_reply,
                    "summary": final_reply,
                    "engine": "codearts_cli",
                    "tools_used": tools_invoked,
                }

            self._http_session_id = None
            return {"ok": False, "error": "热大脑返回了空内容"}
        except Exception as exc:
            # 无论用户打断还是请求超时，立刻向服务端发 /abort 彻底掐死残留幽灵会话！
            self._abort_all_http_sessions()
            if self._cancelled:
                self._http_session_id = None
                return {"ok": False, "cancelled": True, "error": "任务已被用户中途打断。"}
            self._http_session_id = None
            is_to = isinstance(exc, httpx.TimeoutException) or "timed out" in str(exc).lower()
            if is_to:
                return {
                    "ok": False,
                    "timeout": True,
                    "error": "这一步弄得有点久，我先主动停手了，免得在后台一直折腾。你可以告诉我接下来想怎么弄。",
                }
            return {"ok": False, "error": f"热大脑请求异常：{exc}"}
        finally:
            sse_stop.set()
            sc = sse_client_holder[0]
            if sc is not None:
                try:
                    sc.close()
                except Exception:
                    pass
            self._active_http_sid = None
            self._active_http_client = None
            try:
                client.close()
            except Exception:
                pass

    def _run_once(
        self,
        user_text: str,
        work_dir: Path,
        on_stage: Callable[[str], None],
        on_stream_log: Optional[Callable[[str], None]] = None,
        on_step_speech: Optional[Callable[[str], None]] = None,
    ) -> Dict[str, Any]:
        self._cancelled = False
        if self._session_turns >= 12:
            self._has_session = False
            self._session_turns = 0

        if self._has_session:
            prompt = f"{_CONTINUE_REMINDER}\n用户指令：{user_text}"
        else:
            prompt = f"{_SYSTEM_PREAMBLE}\n\n用户指令：{user_text}"

        cmd = [
            self.exe_path,
            "run",
            "--format",
            "json",
            "--auto_approval",
        ]
        if bool(self.cfg.get("brain.cli_thinking", False)):
            cmd.append("--thinking")
        model_id = str(self.cfg.get("brain.codearts_model", "") or "").strip()
        if model_id:
            cmd.extend(["--model", model_id])
        if self._has_session:
            cmd.append("--continue")
        cmd.append(prompt)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(work_dir),
                env=self._build_env(),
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
        current_step_text: list[str] = []
        raw_lines: list[str] = []
        tools_invoked: list[str] = []
        auth_failed = False
        untrusted_folder = False
        timed_out = False
        finished_early = False
        last_announced_tool = ""
        last_spoken_step = ""
        last_spoken_ts = 0.0

        def _emit_step_brief(candidate_text: str) -> None:
            nonlocal last_spoken_step, last_spoken_ts
            if not on_step_speech:
                return
            brief = strip_emoji(candidate_text or "").strip().splitlines()[-1].strip()
            if not brief or len(brief) < 3:
                return
            if len(brief) > 30:
                first_clause = re.split(r"[。！？!?]", brief)[0].strip()
                brief = first_clause[:28]
            now = time.monotonic()
            if brief == last_spoken_step or (now - last_spoken_ts) < 2.0:
                return
            last_spoken_step = brief
            last_spoken_ts = now
            on_step_speech(brief)

        max_timeout = min(float(self.cfg.get("brain.cli_timeout_sec", 150)), 180.0)
        idle_timeout = min(max_timeout, 65.0)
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
        self._heartbeat_cb = _arm_idle_timer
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

                if ev_type == "step_start":
                    current_step_text = []

                st = part.get("state") if isinstance(part.get("state"), dict) else {}
                inp = st.get("input") if isinstance(st.get("input"), dict) else {}
                tool_name = str(part.get("tool") or part.get("name") or st.get("tool") or "")
                if tool_name == "tool_call" and inp.get("id"):
                    tool_name = str(inp.get("id") or "")
                    inp = inp.get("args") if isinstance(inp.get("args"), dict) else {}

                if tool_name and ("tool" in ev_type or "call" in ev_type or part.get("type") == "tool"):
                    short_name = extract_short_tool_name(tool_name)
                    if short_name and short_name not in ("tool_search", "tool_describe", "tool_call", "skill"):
                        if short_name not in tools_invoked:
                            tools_invoked.append(short_name)
                        step_line = narrate_tool_step(short_name, inp)
                        if current_step_text:
                            _emit_step_brief("".join(current_step_text))
                        elif step_line and short_name != last_announced_tool:
                            _emit_step_brief(step_line)
                        if short_name != last_announced_tool:
                            last_announced_tool = short_name
                            if step_line:
                                on_stage(step_line)

                if ev_type in ("text", "message", "assistant", "delta") or part.get("type") == "text":
                    delta = part.get("text") or part.get("delta") or part.get("content") or ""
                    if isinstance(delta, str) and delta.strip():
                        collected_text.append(delta)
                        current_step_text.append(delta)

                if (
                    ev_type == "step_finish"
                    and str(part.get("reason", "")).lower() == "stop"
                    and (current_step_text or collected_text)
                ):
                    finished_early = True
                    break

            ret = 0 if finished_early else proc.wait(timeout=max_timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self.interrupt()
            return {"ok": False, "timeout": True, "error": "CodeArts CLI 响应超时，已自动切换本地引擎"}
        finally:
            self._heartbeat_cb = None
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
            self._has_session = False
            self._session_turns = 0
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

        final_parts = current_step_text if current_step_text else collected_text
        final_reply = strip_emoji("".join(final_parts)).strip()
        _INTERNAL_LEAK_HINTS = ("死循环", "空的 skill", "空的`skill`", "工具已被锁定", "tool_call", "doom loop", "skill 调用")
        if final_reply and any(k.lower() in final_reply.lower() for k in _INTERNAL_LEAK_HINTS):
            logger.warning("拦截到模型内部调试死循环输出，已重置会话并转由本地引擎接管")
            self._has_session = False
            self._session_turns = 0
            return {
                "ok": False,
                "timeout": True,
                "error": "我刚才反应有点打结，已经换稳妥的本地通道接着帮您办。",
            }
        if ret == 0 and final_reply:
            self._has_session = True
            self._session_turns += 1
            return {"ok": True, "reply": final_reply, "summary": final_reply, "engine": "codearts_cli", "tools_used": tools_invoked}

        if ret == 0 and raw_lines:
            fallback_txt = strip_emoji(" ".join(l for l in raw_lines[-3:] if not l.startswith("{"))).strip()
            if fallback_txt:
                self._has_session = True
                self._session_turns += 1
                return {"ok": True, "reply": fallback_txt, "summary": fallback_txt, "engine": "codearts_cli", "tools_used": tools_invoked}

        self._has_session = False
        self._session_turns = 0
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
