"""标准 stdio MCP Server 2/4：结构化音乐歌单、全局媒体与 Steam 游戏明文库 (shengban_media_mcp)。"""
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

mcp = MCPServer("shengban_media_mcp")


@mcp.tool()
def steam_list_installed_games() -> str:
    """【探路】<0.02秒直读本机全部磁盘的 Steam 游戏清单文件 (.vdf/.acf)，零弹窗列出所有已安装游戏与 AppID。"""
    return dispatch_service("media.steam_list")


@mcp.tool()
def steam_launch_game(appid_or_name: str, launch_protocol: bool = True) -> str:
    """通过 Steam 官方协议直接启动已确认安装的游戏。调用前必先经 steam_list_installed_games 确认。"""
    return dispatch_service(
        "media.steam_launch",
        appid_or_name=appid_or_name,
        launch_protocol=launch_protocol,
    )


@mcp.tool()
def music_list_playlists() -> str:
    """【探路】获取当前所有结构化歌单名称、曲目数与首尾曲预览。用户仅说“我的歌单”等模糊词时必须先调用本工具。"""
    return dispatch_service("media.list_playlists")


@mcp.tool()
def music_list_tracks(playlist_name: str) -> str:
    """【探路】查看指定歌单内的全部 1..N 歌曲明细，明确返回第一首与最后一首歌名。"""
    return dispatch_service("media.list_tracks", playlist_name=playlist_name)


@mcp.tool()
def music_play_target(
    playlist_name: str = "",
    track_query: str = "",
    position: str = "",
    trigger_os_launch: bool = True,
) -> str:
    """按精确歌单名与位置 (first/last/序号) 或明确歌名直接起播音乐并核验状态。"""
    return dispatch_service(
        "media.play_target",
        playlist_name=playlist_name,
        track_query=track_query,
        position=position,
        trigger_os_launch=trigger_os_launch,
    )


@mcp.tool()
def media_transport_control(action: str = "status", volume_pct: int | None = None) -> str:
    """全局媒体与系统音量秒控 (status / play / pause / play_pause / next / prev / volume_up / volume_down / mute / set_volume)。"""
    return dispatch_service("media.transport", action=action, volume_pct=volume_pct)


if __name__ == "__main__":
    mcp.run(transport="stdio")
