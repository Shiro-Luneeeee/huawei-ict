"""标准 stdio MCP Server 1/4：办公文档、表格核算与本地极速搜文件 (shengban_office_mcp)。"""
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

mcp = MCPServer("shengban_office_mcp")


@mcp.tool()
def file_search(keyword: str = "", recent_hours: float = 0.0, search_content: bool = False) -> str:
    """【探路】在桌面、下载、文档及聊天附件目录中按关键词、最近时间或文档正文查找文件真实路径。"""
    return dispatch_service(
        "office.file_search",
        keyword=keyword,
        recent_hours=recent_hours,
        search_content=search_content,
    )


@mcp.tool()
def excel_inspect(file_query: str) -> str:
    """【探路】查看 Excel 表格的工作表名称、列名与数据行数结构。"""
    return dispatch_service("office.excel_inspect", file_query=file_query)


@mcp.tool()
def excel_calculate(file_query: str, target_column: str = "", category_filter: str = "") -> str:
    """精准核算 Excel 表格指定列或指定类别（如差旅费）的总金额，返回精确数值与命中行数。"""
    return dispatch_service(
        "office.excel_calculate",
        file_query=file_query,
        target_column=target_column,
        category_filter=category_filter,
    )


@mcp.tool()
def doc_read(file_query: str = "", section_index: int | None = None, keyword: str = "") -> str:
    """读取本机 Word / PDF / TXT / Markdown 文档：返回目录或指定章节正文、或按关键词检索条款。"""
    return dispatch_service(
        "office.doc_read",
        file_query=file_query,
        section_index=section_index,
        keyword=keyword,
    )


@mcp.tool()
def doc_diff(file_a: str, file_b: str) -> str:
    """对比两份 Word / PDF / TXT 文档的内容差异，逐条列出新增、删除与修改部分。"""
    return dispatch_service("office.doc_diff", file_a=file_a, file_b=file_b)


@mcp.tool()
def doc_write(
    mode: str = "create",
    title: str = "",
    content: str = "",
    file_query: str = "",
    sections_json: str = "",
    save_dir: str = "desktop",
) -> str:
    """生成全新排版 Word 文档 (mode='create') 或安全追加写入已有 Word 文档末尾 (mode='append'，自动双震确认并留快照)。"""
    return dispatch_service(
        "office.doc_write",
        mode=mode,
        title=title,
        content=content,
        file_query=file_query,
        sections_json=sections_json,
        save_dir=save_dir,
    )


@mcp.tool()
def audio_file_transcribe(file_query: str) -> str:
    """通过华为云极速录音识别将本机音频/会议录音文件或 OBS 音频转为完整中文文字。"""
    return dispatch_service("office.audio_transcribe", file_query=file_query)


if __name__ == "__main__":
    mcp.run(transport="stdio")
