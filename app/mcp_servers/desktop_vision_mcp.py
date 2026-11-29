"""标准 stdio MCP Server 5/5：原版桌面视觉与控件兜底工具集 (shengban_desktop_mcp)。

定位：快路优先、视觉兜底——
- 算表/写文档/Steam清单/结构化歌单/系统通知/浏览器插件 DOM 等确定性快路优先执行；
- 当需要看当前桌面图标、看非浏览器软件窗口（微信/苹果音乐/设置/任意第三方软件）、
  多屏滑全阅读，或在无公开协议的界面执行点击/输入时，由本服务接管兜底！
"""
from __future__ import annotations

import sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

from app.mcp_servers._bridge import dispatch_service

mcp = MCPServer("shengban_desktop_mcp")


@mcp.tool()
def screen_inspect_current(target_hint: str = "", sweep_scroll: bool = True) -> str:
    """【探路·首选】智能识别眼前真正激活的画面：桌面就读桌面文件与图标，浏览器就滑屏读整页，其他软件就 UIA+OCR 滑屏读全内容。"""
    return dispatch_service(
        "desktop.inspect_current_screen",
        target_hint=target_hint,
        sweep_scroll=sweep_scroll,
    )


@mcp.tool()
def screen_continue_reading() -> str:
    """接着往下念刚才网页或桌面窗口还没念完的剩余正文内容。"""
    return dispatch_service("desktop.continue_reading")


@mcp.tool()
def desktop_inspect_ui(app_query: str = "", force_ocr: bool = False, sweep_scroll: bool = True) -> str:
    """【探路·视觉兜底】结构化读取指定或当前软件窗口的 2D 版面（左侧栏/顶栏/主正文/主按钮），支持 UIA+OCR 补位与上下左右滑屏读全。"""
    return dispatch_service(
        "desktop.inspect_ui",
        app_query=app_query,
        force_ocr=force_ocr,
        sweep_scroll=sweep_scroll,
    )


@mcp.tool()
def desktop_structured_nav(
    app_query: str = "",
    action: str = "read_focus",
    target_text: str = "",
    region: str = "any",
    max_steps: int = 12,
) -> str:
    """【第2/3顺位·结构化控件与键盘焦点导航】在协议直达不可用时优先使用：支持 UIA 按钮精准选中/触发(select/invoke)、带焦点朗读的 Tab 切换查找(tab_find)、一键跳底/跳顶(jump_bottom/jump_top)与 Ctrl+F 站内搜(search)，严禁跳过本工具直接手滚鼠标！"""
    return dispatch_service(
        "desktop.structured_nav",
        app_query=app_query,
        action=action,
        target_text=target_text,
        region=region,
        max_steps=max_steps,
    )


@mcp.tool()
def desktop_scroll(direction: str = "down", region: str = "main", amount: int = 1) -> str:
    """【第4顺位·最后保底】仅在前三级（协议/UIA/键盘导航）全部无效时才允许调用，在活动窗口指定区域滚动。"""
    return dispatch_service("desktop.scroll", direction=direction, region=region, amount=amount)


@mcp.tool()
def desktop_click_element(
    index: int | None = None,
    text_query: str = "",
    action: str = "click",
    scroll_if_missing: bool = True,
    region: str = "main",
) -> str:
    """【视觉兜底】四层自愈点击：仅在无快捷协议/无浏览器 DOM 时点击桌面软件按钮或卡片，支持 click/double_click/play/right_click。"""
    return dispatch_service(
        "desktop.click_element",
        index=index,
        text_query=text_query,
        action=action,
        scroll_if_missing=scroll_if_missing,
        region=region,
    )


@mcp.tool()
def desktop_type_text(text: str, press_enter: bool = False, clear_first: bool = True) -> str:
    """向当前聚焦软件输入框安全输入中英文文字（默认先清空旧词防拼接）。"""
    return dispatch_service(
        "desktop.type_text",
        text=text,
        press_enter=press_enter,
        clear_first=clear_first,
    )


@mcp.tool()
def desktop_press_keys(keys: str) -> str:
    """向当前活动窗口发送快捷键或组合键（如 space、enter、escape、pagedown）。"""
    return dispatch_service("desktop.press_keys", keys=keys)


@mcp.tool()
def desktop_focus_and_scale(app_query: str, scale_pct: int = 175, clear_screen: bool = True) -> str:
    """将目标软件窗口清屏置顶并安全放大至 175%-200%（找不到时自动启动唤醒）。"""
    return dispatch_service(
        "desktop.focus_and_scale",
        app_query=app_query,
        scale_pct=scale_pct,
        clear_screen=clear_screen,
    )


@mcp.tool()
def desktop_clear_screen() -> str:
    """一键清屏：把当前桌面上所有无关窗口（保留声伴浮条）最小化收起来，露出干净桌面。"""
    return dispatch_service("desktop.clear_screen")


@mcp.tool()
def desktop_launch_app(app_query: str, clear_screen: bool = True, scale_pct: int = 175) -> str:
    """清屏并启动或唤醒本机软件（支持微信托盘唤醒及 Apple Music、设置等商店应用）。"""
    return dispatch_service(
        "desktop.launch_app",
        app_query=app_query,
        clear_screen=clear_screen,
        scale_pct=scale_pct,
    )


@mcp.tool()
def desktop_send_chat_message(recipient: str, message_text: str) -> str:
    """在微信/QQ 当前聊天窗安全发送消息（发前强制朗读收件人与正文并双震确认）。"""
    return dispatch_service("desktop.send_chat_message", recipient=recipient, message_text=message_text)


@mcp.tool()
def desktop_find_wechat_file(keyword: str = "报名表", copy_to_desktop: bool = True) -> str:
    """查找微信文件目录与本地常用目录里的最新附件，可选自动存到桌面并读出结构。"""
    return dispatch_service("desktop.find_wechat_file", keyword=keyword, copy_to_desktop=copy_to_desktop)


@mcp.tool()
def wechat_read_messages(contact_query: str) -> str:
    """【视觉兜底】当系统通知里找不到历史对话时，直接进微信左侧会话列表按文字/同音找人并区分“你说/对方说”读真实聊天记录。"""
    return dispatch_service("desktop.wechat_read_messages", contact_query=contact_query)


@mcp.tool()
def music_play_control(goal: str = "", playlist_query: str = "", song_query: str = "", position: str = "") -> str:
    """【视觉兜底】当结构化歌单无法满足需求时，聚焦苹果音乐进目标歌单点播并用系统音频核验。"""
    return dispatch_service(
        "desktop.music_play_control",
        goal=goal,
        playlist_query=playlist_query,
        song_query=song_query,
        position=position,
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
