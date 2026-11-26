r"""声伴本地零端口 stdio MCP Server（供华为云 CodeArts CLI 直接挂载调用）。

通过 Windows 本地命名管道 (\\.\pipe\shengban_local_ipc) 与声伴主程序通信，
不监听任何 TCP/UDP 端口，所有敏感操作自动受主程序双震硬拦截网关保护。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

# 确保作为独立子进程启动时能导入 app 包
_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer

from app.safety.ipc_pipe import call_pipe

mcp = MCPServer("shengban_local_tools")


def _rpc(tool: str, **kwargs) -> str:
    try:
        resp = call_pipe({"op": "tool", "tool": tool, "args": kwargs}, timeout_ms=70000)
        return json.dumps(resp, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": f"声伴主程序管道通信失败：{exc}"}, ensure_ascii=False)


@mcp.tool()
def office_analyze_excel(file_query: str, target_column: str = "", category_filter: str = "") -> str:
    """核算本地 Excel 表格的指定列或指定类别总额（如“3月份报销表”中的“差旅费”），返回核验结果。"""
    return _rpc(
        "office_analyze_excel",
        file_query=file_query,
        target_column=target_column,
        category_filter=category_filter,
    )


@mcp.tool()
def office_append_word(file_query: str, content_to_append: str, confirm_description: str = "") -> str:
    """向 Word 文档末尾安全写入汇总文字（自动留存快照并触发本地双震拦截确认，写入后自动重开核验）。"""
    return _rpc(
        "office_append_word",
        file_query=file_query,
        content_to_append=content_to_append,
        confirm_description=confirm_description,
    )


@mcp.tool()
def office_read_word(file_query: str) -> str:
    """读取本地 Word 文档的段落数与末尾摘要。"""
    return _rpc("office_read_word", file_query=file_query)


@mcp.tool()
def web_open_demo_shop() -> str:
    """在浏览器中打开内置网购演示网页（用于测试去广告、1/2/3号编号与结算双震拦截）。"""
    return _rpc("web_open_demo_shop")


@mcp.tool()
def web_scan_zones() -> str:
    """扫描当前活动浏览器网页：滤除悬浮广告与弹窗，返回页面标题、核心正文段落 (key_paragraphs) 及随页面真实结构动态发现的 1..N 个分区与条目预览 (zones)。"""
    return _rpc("web_scan_zones")


@mcp.tool()
def web_read_zone(zone_id: int, item_index: int | None = None) -> str:
    """朗读网页指定编号分区的全部条目或指定第几项的规格与价格。"""
    return _rpc("web_read_zone", zone_id=zone_id, item_index=item_index)


@mcp.tool()
def web_act_zone(zone_id: int, action: str = "click", item_index: int = 1, input_text: str = "") -> str:
    """直连操作网页指定编号分区的真实 DOM 元素（action 可选 click 或 fill），敏感按钮会自动双震拦截。"""
    return _rpc(
        "web_act_zone",
        zone_id=zone_id,
        action=action,
        item_index=item_index,
        input_text=input_text,
    )


@mcp.tool()
def desktop_clear_screen() -> str:
    """清屏/返回桌面：将除声伴浮条外的无关窗口全部最小化收起，避免页面遮挡干扰后续操作。"""
    return _rpc("desktop_clear_screen")


@mcp.tool()
def desktop_launch_app(app_query: str, clear_screen: bool = True, scale_pct: int = 175) -> str:
    """先清屏去除遮挡，再直接启动或唤醒本机已安装的软件（如微信、QQ、记事本、Word、Excel、浏览器，即便软件未启动或缩在系统托盘也能直接拉起并置顶放大）。"""
    return _rpc(
        "desktop_launch_app",
        app_query=app_query,
        clear_screen=clear_screen,
        scale_pct=scale_pct,
    )


@mcp.tool()
def desktop_list_windows() -> str:
    """列出当前桌面已打开的可见窗口列表。注意：仅当用户明确问“电脑开了哪些软件/窗口”时才调用；平时问当前页面有什么时严禁调用。"""
    return _rpc("desktop_list_windows")


@mcp.tool()
def desktop_focus_and_scale(app_query: str, scale_pct: int = 175, clear_screen: bool = True) -> str:
    """将目标桌面软件窗口（如微信、记事本、Word、Excel）清屏置顶聚焦并安全放大至 175%-200%；如果软件未打开或缩在托盘会自动启动唤醒。"""
    return _rpc("desktop_focus_and_scale", app_query=app_query, scale_pct=scale_pct, clear_screen=clear_screen)


@mcp.tool()
def desktop_inspect_ui(app_query: str = "", force_ocr: bool = False, sweep_scroll: bool | None = None) -> str:
    """读取当前活动窗口（或指定软件窗口）的核心正文文本块 (content_blocks) 与动态可操作选项 (elements)。窗口放大后默认会自动上下左右多屏巡航滑动读全溢出内容并自动滚回原点。"""
    return _rpc("desktop_inspect_ui", app_query=app_query, force_ocr=force_ocr, sweep_scroll=sweep_scroll)


@mcp.tool()
def desktop_click_element(index: int | None = None, text_query: str = "") -> str:
    """按编号或名称点击当前桌面窗口中的元素，敏感按钮会自动触发双震拦截确认。"""
    return _rpc("desktop_click_element", index=index, text_query=text_query)


@mcp.tool()
def desktop_find_wechat_file(keyword: str, copy_to_desktop: bool = True) -> str:
    """检索微信文件目录与本地常用目录中的最新附件（如“报名表”），可自动存至桌面并读出表格列结构。"""
    return _rpc("desktop_find_wechat_file", keyword=keyword, copy_to_desktop=copy_to_desktop)


@mcp.tool()
def privacy_redacted_capture() -> str:
    """对当前电脑屏幕自动识别密码框与手机号/身份证/银行卡隐私并模糊打码，导出脱敏求助截图。"""
    return _rpc("privacy_redacted_capture")


@mcp.tool()
def undo_last_action() -> str:
    """撤回最近一次文件写入、网页跳转或窗口缩放快照，并核验恢复结果。"""
    return _rpc("undo_last_action")


if __name__ == "__main__":
    mcp.run(transport="stdio")
