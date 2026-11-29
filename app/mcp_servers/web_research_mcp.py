"""标准 stdio MCP Server 3/4：免弹窗联网问答、网页正文去噪、小说读章与语义浏览控制 (shengban_web_mcp)。"""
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

mcp = MCPServer("shengban_web_mcp")


@mcp.tool()
def web_direct_search(query: str) -> str:
    """【探路/直答】后台直接检索问题与知识摘要，不弹窗即可拿到干净答案（替代手动去网页打字提问）。"""
    return dispatch_service("web.direct_search", query=query)


@mcp.tool()
def web_fetch_clean_page(url: str) -> str:
    """【探路】通过纯网络请求抓取并去噪提取指定网页的标题与核心正文段落。"""
    return dispatch_service("web.fetch_clean_page", url=url)


@mcp.tool()
def novel_search_and_read(book_name: str, chapter_query: str = "第一章") -> str:
    """在起点搜索小说并提取试读/第一章干净故事正文。"""
    return dispatch_service("web.novel_read", book_name=book_name, chapter_query=chapter_query)


@mcp.tool()
def browser_scan_current_page() -> str:
    """【探路】直接读取当前正在浏览的网页标题与核心重点摘要（不重新跳转网址）。"""
    return dispatch_service("web.scan_current")


@mcp.tool()
def browser_open_and_snapshot(url_or_query: str, new_tab: bool = False) -> str:
    """【探路】使用谷歌浏览器打开网址或搜索页，并返回语义分区与页面摘要快照。"""
    return dispatch_service("web.open_and_snapshot", url_or_query=url_or_query, new_tab=new_tab)


@mcp.tool()
def browser_act_semantic(
    zone_id: int = 0,
    item_index: int = 1,
    text_query: str = "",
    action: str = "click",
    input_text: str = "",
) -> str:
    """基于浏览器语义树直连点击、朗读分区或填表（action 可选 click / fill / read；敏感按钮自动双震拦截）。"""
    return dispatch_service(
        "web.act_semantic",
        zone_id=zone_id,
        item_index=item_index,
        text_query=text_query,
        action=action,
        input_text=input_text,
    )


@mcp.tool()
def browser_tabs_manage(action: str = "list", title_query: str = "", tab_index: int | None = None) -> str:
    """管理浏览器多标签页：action 可选 list / switch / close / compare。"""
    return dispatch_service("web.tabs_manage", action=action, title_query=title_query, tab_index=tab_index)


@mcp.tool()
def browser_open_demo_shop() -> str:
    """打开本地无障碍网购演示页（用于验证网页分区朗读与结算双震确认）。"""
    return dispatch_service("web.open_demo_shop")


if __name__ == "__main__":
    mcp.run(transport="stdio")
