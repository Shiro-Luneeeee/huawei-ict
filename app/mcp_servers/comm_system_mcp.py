"""标准 stdio MCP Server 4/4：Windows 通知中心读消息、结构化发送、应用启停与安全管家 (shengban_comm_mcp)。"""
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

mcp = MCPServer("shengban_comm_mcp")


@mcp.tool()
def notification_list_recent(app_filter: str = "", sender_filter: str = "", limit: int = 10) -> str:
    """【探路】从 Windows 系统通知底层与本地收件箱免开窗读取微信/QQ/飞书/邮箱新消息，支持同音发件人候选提示。"""
    return dispatch_service(
        "comm.notifications",
        app_filter=app_filter,
        sender_filter=sender_filter,
        limit=limit,
    )


@mcp.tool()
def comm_send_message(channel: str = "feishu", recipient: str = "", message_text: str = "") -> str:
    """通过开放消息接口发送消息（强制触发双震硬拦截确认；channel 可选 feishu / dingtalk / email / wechat）。"""
    return dispatch_service(
        "comm.send_message",
        channel=channel,
        recipient=recipient,
        message_text=message_text,
    )


@mcp.tool()
def app_list_installed_or_running(query: str = "", scope: str = "all") -> str:
    """【探路】枚举当前电脑开着的窗口标题或开始菜单已装软件列表。"""
    return dispatch_service("comm.list_apps", query=query, scope=scope)


@mcp.tool()
def app_launch_or_close(app_name: str = "", action: str = "launch") -> str:
    """启动、关闭指定软件或一键清屏（action 可选 launch / close / clear_screen）。"""
    return dispatch_service("comm.app_control", app_name=app_name, action=action)


@mcp.tool()
def system_health_and_status(check_type: str = "summary") -> str:
    """电脑体检：查询时间、电量、Wi-Fi 联网、前台卡死检测、强关卡死窗口或锁屏。"""
    return dispatch_service("comm.system_status", check_type=check_type)


@mcp.tool()
def clipboard_and_reminder(
    domain: str = "clipboard",
    action: str = "list",
    content: str = "",
    time_expr: str = "",
    item_index: int = 1,
) -> str:
    """管理剪贴板记录 (domain='clipboard')、定时备忘提醒 (domain='reminder')、盯梢雷达 (domain='watch') 与专属连招 (domain='macro')。"""
    return dispatch_service(
        "comm.clipboard_or_reminder",
        domain=domain,
        action=action,
        content=content,
        time_expr=time_expr,
        item_index=item_index,
    )


@mcp.tool()
def safety_undo_or_privacy_capture(action: str = "undo") -> str:
    """撤回最近一次文件或网页操作快照 (action='undo')，或生成隐私自动打码求助截图 (action='privacy_capture')。"""
    return dispatch_service("comm.safety", action=action)


@mcp.tool()
def voice_manage(action: str = "status", target: str = "") -> str:
    """查看/测试当前华为云语音识别与真人语音状态 (action='status'/'greeting')、切换音色 ('switch') 或查询上海一声音复刻 ('vcs_list')。"""
    return dispatch_service("comm.voice_manage", action=action, target=target)


if __name__ == "__main__":
    mcp.run(transport="stdio")
