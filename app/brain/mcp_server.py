r"""声伴本地零端口 stdio MCP Server（供华为云 CodeArts CLI 直接挂载调用，v3.0 全能工具箱）。

通过 Windows 本地命名管道 (\\.\pipe\shengban_local_ipc) 与声伴主程序通信，
不监听任何 TCP/UDP 端口，所有敏感操作自动受主程序双震硬拦截网关保护。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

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
        resp = call_pipe({"op": "tool", "tool": tool, "args": kwargs}, timeout_ms=75000)
        return json.dumps(resp, ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "error": f"声伴主程序管道通信失败：{exc}"}, ensure_ascii=False)


# ======================== 办公与文档全能工具 ========================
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
def doc_read_file(file_query: str = "", section_index: int | None = None, keyword: str = "") -> str:
    """统一读取本机 PDF / Word / TXT / Markdown / Excel 长文档：返回章节目录与核心预览，支持按 section_index 分段听书或按 keyword 精准追问条款。"""
    return _rpc("doc_read_file", file_query=file_query, section_index=section_index, keyword=keyword)


@mcp.tool()
def doc_diff_files(file_a: str, file_b: str) -> str:
    """横向对比两版文档/合同（Word / PDF / TXT / MD），直接列出所有新增、删除与修改的条款差异。"""
    return _rpc("doc_diff_files", file_a=file_a, file_b=file_b)


@mcp.tool()
def doc_create_clean(title: str, sections_json: str = "", filename: str = "", save_dir: str = "desktop", content: str = "") -> str:
    """按体面清晰的版式生成 Word 文档（.docx）并保存至桌面。sections_json 可传纯文本或 JSON 数组 [{"heading":"标题","content":"正文"}]；也可直接传 content 纯正文。"""
    return _rpc("doc_create_clean", title=title, sections_json=sections_json, filename=filename, save_dir=save_dir, content=content)


@mcp.tool()
def file_fuzzy_search(keyword: str = "", recent_hours: float = 0.0, search_content: bool = False) -> str:
    """在桌面、下载、文档与微信附件目录中按文件名、最近修改时间或文档正文关键词模糊找旧文件/近期下载文件。"""
    return _rpc("file_fuzzy_search", keyword=keyword, recent_hours=recent_hours, search_content=search_content)


# ======================== 网页去噪、DOM 直连导航与防坑护盾 ========================
@mcp.tool()
def web_open_demo_shop() -> str:
    """在浏览器中打开内置网购演示网页（用于测试去广告、分区编号与结算双震拦截）。"""
    return _rpc("web_open_demo_shop")


@mcp.tool()
def web_navigate(url_or_query: str, new_tab: bool = False) -> str:
    """用浏览器直接跳到指定网址或站点内搜索结果（支持传网址如 www.qidian.com / gemini.google.com，或直接传“起点 冬日重现”、“B站 盲人电脑”），严禁用 Ctrl+L 手敲！"""
    return _rpc("web_navigate", url_or_query=url_or_query, new_tab=new_tab)


@mcp.tool()
def web_click_text(text_query: str) -> str:
    """按文字直接点击当前网页里的真实 DOM 链接或按钮（如“书籍详情”、“免费试读”、“第一章”），0 坐标偏差，严禁拿 desktop_click_element 去盲点网页文字！"""
    return _rpc("web_click_text", text_query=text_query)


@mcp.tool()
def web_fill_input(text: str, input_hint: str = "", submit: bool = True) -> str:
    """向当前网页搜索框或 AI 对话框（含 Gemini / ChatGPT / 搜索框）精准输入文字并自动提交发送。"""
    return _rpc("web_fill_input", text=text, input_hint=input_hint, submit=submit)


@mcp.tool()
def web_scan_zones() -> str:
    """扫描当前活动浏览器网页：滤除悬浮广告与弹窗，返回干净标题、正文核心段落、动态 1..N 分区预览，以及自动续费/诱导下载风险提示 (risk_alerts)。"""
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
def web_list_tabs() -> str:
    """列出当前浏览器打开的全部普通网页标签页，帮助盲人理清多标签迷路。"""
    return _rpc("web_list_tabs")


@mcp.tool()
def web_switch_tab(title_query: str = "", tab_index: int | None = None) -> str:
    """按标题关键词或序号切换回指定的浏览器标签页。"""
    return _rpc("web_switch_tab", title_query=title_query, tab_index=tab_index)


@mcp.tool()
def web_close_tabs(mode: str = "duplicates", title_query: str = "") -> str:
    """清理浏览器标签页：mode='duplicates' 关闭重复标签，mode='others' 关闭除当前页外全部标签，或按 title_query 关闭指定标签。"""
    return _rpc("web_close_tabs", mode=mode, title_query=title_query)


@mcp.tool()
def web_compare_tabs(tab_id_a: int | None = None, tab_id_b: int | None = None) -> str:
    """横向同时读取浏览器里两个标签页的内容（默认对比当前页与另一页），用于网购比价或信息找不同。"""
    return _rpc("web_compare_tabs", tab_id_a=tab_id_a, tab_id_b=tab_id_b)


# ======================== 桌面操控、结构化识屏与影音核验 ========================
@mcp.tool()
def desktop_clear_screen() -> str:
    """清屏/返回桌面：将除声伴浮条外的无关窗口全部最小化收起，避免页面遮挡干扰后续操作。"""
    return _rpc("desktop_clear_screen")


@mcp.tool()
def desktop_launch_app(app_query: str, clear_screen: bool = True, scale_pct: int = 175) -> str:
    """先清屏去除遮挡，再直接启动或唤醒本机已安装的软件（支持微信托盘唤醒及 Apple Music、设置、照片等商店应用）。"""
    return _rpc("desktop_launch_app", app_query=app_query, clear_screen=clear_screen, scale_pct=scale_pct)


@mcp.tool()
def desktop_list_windows() -> str:
    """列出当前桌面已打开的可见窗口列表。仅当用户明确问“电脑开了哪些软件”时才调用。"""
    return _rpc("desktop_list_windows")


@mcp.tool()
def desktop_focus_and_scale(app_query: str, scale_pct: int = 175, clear_screen: bool = True) -> str:
    """将目标桌面软件窗口清屏置顶聚焦并安全放大至 175%-200%；找不到时自动启动唤醒。"""
    return _rpc("desktop_focus_and_scale", app_query=app_query, scale_pct=scale_pct, clear_screen=clear_screen)


@mcp.tool()
def desktop_inspect_ui(app_query: str = "", force_ocr: bool = False, sweep_scroll: bool = False) -> str:
    """结构化识屏：返回窗口 2D 版面 layout（left_sidebar 左侧栏 / top_bar 顶栏 / main_content 主正文 / main_actions 主按钮卡片），自动对缺失正文的主内容区做极速 OCR 补位。平时快速看当前屏用 sweep_scroll=False。"""
    return _rpc("desktop_inspect_ui", app_query=app_query, force_ocr=force_ocr, sweep_scroll=sweep_scroll)


@mcp.tool()
def desktop_scroll(direction: str = "down", region: str = "main", amount: int = 1) -> str:
    """在活动窗口指定区域（left 左侧栏 / main 右侧主区 / center 居中）按方向（down/up/left/right）滚动并停在原地，顺手返回新露出的内容与选项。"""
    return _rpc("desktop_scroll", direction=direction, region=region, amount=amount)


@mcp.tool()
def desktop_click_element(
    index: int | None = None,
    text_query: str = "",
    action: str = "click",
    scroll_if_missing: bool = True,
    region: str = "main",
) -> str:
    """四层自愈精准点击：支持缓存模糊匹配、实时深层 UIA、实时视觉 OCR（含拆词拼接）与向下滚屏补搜，并返回点击后画面是否变化的反馈 (screen_changed)。action 可选 click / double_click / play / right_click。"""
    return _rpc(
        "desktop_click_element",
        index=index,
        text_query=text_query,
        action=action,
        scroll_if_missing=scroll_if_missing,
        region=region,
    )


@mcp.tool()
def desktop_type_text(text: str, press_enter: bool = False, clear_first: bool = True) -> str:
    """向当前聚焦输入框安全输入中英文文字（默认 clear_first=True 先全选清空旧搜索词防拼接），可选自动按回车。"""
    return _rpc("desktop_type_text", text=text, press_enter=press_enter, clear_first=clear_first)


@mcp.tool()
def desktop_press_keys(keys: str) -> str:
    """向当前活动窗口发送按键或组合键（如 space、enter、escape、ctrl+f、pagedown）。"""
    return _rpc("desktop_press_keys", keys=keys)


@mcp.tool()
def desktop_send_chat_message(recipient: str, message_text: str) -> str:
    """在微信/QQ 当前聊天窗安全发送消息：发前强制朗读收件人与完整正文并触发双震硬拦截确认，杜绝发错人。"""
    return _rpc("desktop_send_chat_message", recipient=recipient, message_text=message_text)


@mcp.tool()
def desktop_find_wechat_file(keyword: str, copy_to_desktop: bool = True) -> str:
    """检索微信文件目录与本地常用目录中的最新附件（如“报名表”），可自动存至桌面并读出表格列结构。"""
    return _rpc("desktop_find_wechat_file", keyword=keyword, copy_to_desktop=copy_to_desktop)


@mcp.tool()
def desktop_media_control(action: str = "status", volume_pct: int | None = None) -> str:
    """全域影音秒控与 Windows SMTC 真声核验：action 可选 status（查真正在播哪首歌/是否播放中）、play、pause、play_pause、next、prev、volume_up、volume_down、mute、set_volume（配合 volume_pct 0~100）。"""
    return _rpc("desktop_media_control", action=action, volume_pct=volume_pct)


# ======================== 系统管家、剪贴板、提醒、盯梢与连招宏 ========================
@mcp.tool()
def system_diagnose(action: str = "summary") -> str:
    """电脑贴身管家与卡死急救：action 可选 summary（全检）、time（报时）、battery（电量）、network（Wi-Fi/联网）、kill_hung（双震确认强关未响应软件）、lock（双震确认锁屏）。"""
    return _rpc("system_diagnose", action=action)


@mcp.tool()
def clipboard_history(action: str = "list", item_index: int = 1) -> str:
    """剪贴板记忆库：action='list' 列出最近复制的非密码记录；action='paste' 将第 item_index 条记录直接粘贴进当前聚焦输入框。"""
    return _rpc("clipboard_history", action=action, item_index=item_index)


@mcp.tool()
def reminder_manage(action: str = "list", content: str = "", time_expr: str = "", keyword: str = "") -> str:
    """本地语音备忘录与定时提醒：action 可选 add（配合 content 与可选 time_expr 如“20分钟后/明天上午10点”）、list、delete。到点自动轻声播报提醒。"""
    return _rpc("reminder_manage", action=action, content=content, time_expr=time_expr, keyword=keyword)


@mcp.tool()
def watch_monitor(action: str = "list", watch_type: str = "downloads", keyword: str = "", interval_sec: int = 20) -> str:
    """听觉雷达后台静默盯梢：action='add' 启动盯梢（watch_type='downloads' 盯文件下载完成；watch_type='web_keyword' 盯当前网页出现 keyword 如“有票/出成绩”），'list' 查看，'stop' 全部关闭。"""
    return _rpc("watch_monitor", action=action, watch_type=watch_type, keyword=keyword, interval_sec=interval_sec)


@mcp.tool()
def macro_manage(action: str = "list", name: str = "", instructions: str = "") -> str:
    """自然语言专属连招宏：action='save' 记住口令 name 对应的多步操作 instructions（如“下班放松”），'list' 查看已存连招，'delete' 删除连招。"""
    return _rpc("macro_manage", action=action, name=name, instructions=instructions)


@mcp.tool()
def wechat_read_messages(contact_query: str) -> str:
    """【首选】微信找人与读最新对话闭环：从微信左侧会话列表按文字和同音拼音检索联系人（绝不乱进搜一搜）、点开核对右上角标题后区分“你说/对方说”读出最新聊天。"""
    return _rpc("wechat_read_messages", contact_query=contact_query)


@mcp.tool()
def music_play_control(goal: str = "", playlist_query: str = "", song_query: str = "", position: str = "") -> str:
    """【首选】苹果音乐精准点播闭环：进左栏指定歌单（如喜爱歌曲、systemo）并核对大标题防点偏，支持 position='last'（最后一首/最新添加）或 'first' 或具体 song_query，最后用系统音频核验确认真正在播。"""
    return _rpc("music_play_control", goal=goal, playlist_query=playlist_query, song_query=song_query, position=position)


@mcp.tool()
def web_read_novel(book_name: str, chapter_query: str = "第一章") -> str:
    """【首选】谷歌浏览器起点小说搜读闭环：用 Chrome 打开起点搜书并追踪新标签点进免费试读/第一章，返回干净章节标题与故事正文。"""
    return _rpc("web_read_novel", book_name=book_name, chapter_query=chapter_query)


@mcp.tool()
def web_ask_ai(site: str = "gemini", question: str = "") -> str:
    """【首选】谷歌浏览器网页 AI（如 Gemini）提问闭环：用 Chrome 打开网页并等待流式回答生成稳定后念出结果；若 question 为空只打开页面并提示追问具体问题。"""
    return _rpc("web_ask_ai", site=site, question=question)


@mcp.tool()
def steam_list_games() -> str:
    """【首选】Steam 游戏库查看闭环：聚焦 Steam 并精准点进顶部“库”，完整读出左边列表里的全部游戏名。"""
    return _rpc("steam_list_games")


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
