"""MCP Server 与声伴主程序之间的双模服务分发与命名管道桥（共享 ConfirmGate 双震、快照与服务实例）。"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from app.config import APP_ROOT, AppConfig
from app.safety.ipc_pipe import call_pipe

logger = logging.getLogger("shengban.mcp_servers.bridge")

_STANDALONE_LOCK = threading.Lock()
_STANDALONE_SERVICES: Optional[Dict[str, Any]] = None


def _attach_evidence(res: Dict[str, Any], op: str) -> Dict[str, Any]:
    if not isinstance(res, dict):
        return {"ok": False, "error": f"工具 {op} 返回了无效数据"}
    if res.get("ok") and "verified_evidence" not in res:
        ev: Dict[str, Any] = {"op": op}
        for k in (
            "path", "filename", "total", "matched_rows", "written_text",
            "title", "headline", "count", "playlist", "track", "apps_count",
            "windows_count", "time", "battery_pct", "diff_count", "paragraph_count",
        ):
            if k in res and res[k] is not None:
                ev[k] = res[k]
        res["verified_evidence"] = ev
    return res


def _detect_foreground_context(desktop: Any = None, steam_app: Any = None) -> tuple[str, str]:
    """精准判别当前用户屏幕最前面激活的到底是谁：('desktop' | 'browser' | 'window', title)。"""
    try:
        import win32gui

        fg = win32gui.GetForegroundWindow()
        if fg and win32gui.IsWindow(fg):
            cls = (win32gui.GetClassName(fg) or "").strip()
            title = (win32gui.GetWindowText(fg) or "").strip()
            if cls in ("Progman", "WorkerW") or title == "Program Manager":
                return "desktop", "电脑桌面"
            if title and "声伴" not in title and cls not in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                low_t = title.lower()
                if any(k in low_t for k in ("google chrome", "microsoft edge", " - chrome", " - edge")):
                    return "browser", title
                return "window", title
    except Exception:
        pass

    # 若当前焦点刚好落在声伴自身浮条或任务栏上，则回看最靠前且未最小化的可见窗口；没有则是在看桌面
    wins: list[dict[str, Any]] = []
    if desktop is not None:
        try:
            wins = [w for w in desktop.list_windows() if not w.get("minimized")]
        except Exception:
            wins = []
    elif steam_app is not None:
        try:
            wins = [
                w for w in steam_app._enum_visible_windows()
                if not w.get("minimized") and "声伴" not in str(w.get("title", ""))
            ]
        except Exception:
            wins = []
    if not wins:
        return "desktop", "电脑桌面"
    top_t = str(wins[0].get("title", "")).strip()
    low_t = top_t.lower()
    if any(k in low_t for k in ("google chrome", "microsoft edge", " - chrome", " - edge")):
        return "browser", top_t
    return "window", top_t


def execute_service_op(services: Dict[str, Any], service_op: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """主程序管道处理器与独立 MCP Server 共同复用的单一服务路由分发器。"""
    office = services.get("office")
    docs = services.get("docs")
    sysmedia = services.get("sysmedia")
    steam_app = services.get("steam_app")
    media_lib = services.get("media_lib")
    comm = services.get("comm")
    web = services.get("web")
    web_research = services.get("web_research")
    desktop = services.get("desktop")
    companion = services.get("companion")
    privacy = services.get("privacy")
    snapshots = services.get("snapshots")
    sis = services.get("sis")
    voice_tts = services.get("voice_tts")
    voice_asr = services.get("voice_asr")
    step_speech_cb = services.get("step_speech")

    try:
        # 1. Office & Files
        if service_op == "office.file_search":
            res = docs.fuzzy_search_files(
                keyword=str(args.get("keyword", "")),
                recent_hours=float(args.get("recent_hours", 0.0) or 0.0),
                search_content=bool(args.get("search_content", False)),
            )
            return _attach_evidence(res, service_op)

        if service_op == "office.excel_inspect":
            res = office.inspect_excel(file_query=str(args.get("file_query", "报销表")))
            return _attach_evidence(res, service_op)

        if service_op == "office.excel_calculate":
            res = office.analyze_excel(
                file_query=str(args.get("file_query", "报销表")),
                target_column=str(args.get("target_column", "")),
                category_filter=str(args.get("category_filter", "")),
            )
            return _attach_evidence(res, service_op)

        if service_op == "office.doc_read":
            res = docs.read_document(
                file_query=str(args.get("file_query", "")),
                section_index=args.get("section_index"),
                keyword=str(args.get("keyword", "")),
            )
            return _attach_evidence(res, service_op)

        if service_op == "office.doc_diff":
            res = docs.diff_documents(
                file_a=str(args.get("file_a", "")),
                file_b=str(args.get("file_b", "")),
            )
            return _attach_evidence(res, service_op)

        if service_op == "office.doc_write":
            mode = str(args.get("mode", "create")).strip().lower()
            if mode == "append":
                res = office.append_word_summary(
                    file_query=str(args.get("file_query", "月度汇总")),
                    content_to_append=str(args.get("content", "")),
                    confirm_description=args.get("confirm_description"),
                )
            else:
                raw_sec = args.get("sections_json", "")
                parsed_sec: Any = raw_sec
                if isinstance(raw_sec, str) and raw_sec.strip().startswith(("[", "{")):
                    try:
                        parsed_sec = json.loads(raw_sec)
                    except Exception:
                        parsed_sec = raw_sec
                res = docs.create_clean_word_doc(
                    title=str(args.get("title", "声伴整理文档")),
                    sections=parsed_sec,
                    filename=str(args.get("filename", "")),
                    save_dir=str(args.get("save_dir", "desktop")),
                    content=str(args.get("content", "")),
                )
            return _attach_evidence(res, service_op)

        if service_op == "office.audio_transcribe":
            if sis is None:
                return {"ok": False, "error": "华为云录音识别引擎尚未初始化。"}
            res = sis.transcribe_audio_file(file_path_or_obs=str(args.get("file_query", "")))
            return _attach_evidence(res, service_op)

        # 2. Media & Steam
        if service_op == "media.steam_list":
            return _attach_evidence(steam_app.list_steam_games(), service_op)

        if service_op == "media.steam_launch":
            return _attach_evidence(
                steam_app.launch_steam_game(
                    appid_or_name=str(args.get("appid_or_name", "")),
                    launch_protocol=bool(args.get("launch_protocol", True)),
                ),
                service_op,
            )

        if service_op == "media.list_playlists":
            return _attach_evidence(media_lib.list_playlists(), service_op)

        if service_op == "media.list_tracks":
            return _attach_evidence(
                media_lib.list_playlist_tracks(playlist_name=str(args.get("playlist_name", ""))),
                service_op,
            )

        if service_op == "media.play_target":
            return _attach_evidence(
                media_lib.play_target(
                    playlist_name=str(args.get("playlist_name", "")),
                    track_query=str(args.get("track_query", "")),
                    position=str(args.get("position", "")),
                    sysmedia=sysmedia,
                    trigger_os_launch=bool(args.get("trigger_os_launch", True)),
                ),
                service_op,
            )

        if service_op == "media.transport":
            return _attach_evidence(
                sysmedia.media_control(
                    action=str(args.get("action", "status")),
                    volume_pct=args.get("volume_pct"),
                ),
                service_op,
            )

        # 3. Web & Research
        if service_op == "web.direct_search":
            return _attach_evidence(web_research.direct_search(query=str(args.get("query", ""))), service_op)

        if service_op == "web.fetch_clean_page":
            return _attach_evidence(web_research.fetch_clean_page(url=str(args.get("url", ""))), service_op)

        if service_op == "web.novel_read":
            return _attach_evidence(
                web_research.search_and_read_novel(
                    book_name=str(args.get("book_name", "")),
                    chapter_query=str(args.get("chapter_query", "第一章")),
                    web_ctrl=web,
                ),
                service_op,
            )

        if service_op == "web.scan_current":
            force_browser = bool(args.get("force_browser", False))
            sweep_scroll = bool(args.get("sweep_scroll", True))
            fg_kind, _fg_title = _detect_foreground_context(desktop=desktop, steam_app=steam_app)
            if not force_browser and fg_kind != "browser" and desktop is not None:
                return execute_service_op(
                    services,
                    "desktop.inspect_current_screen",
                    {"target_hint": "桌面" if fg_kind == "desktop" else "", "sweep_scroll": sweep_scroll},
                )
            if getattr(web, "extension_connected", False):
                scan = web.scan_and_denoise_page(sweep_scroll=sweep_scroll)
                if scan.get("ok"):
                    return _attach_evidence(scan, service_op)
                tabs_res = web.list_tabs()
                tabs = (tabs_res.get("tabs") or []) if isinstance(tabs_res, dict) else []
                active_tab = next((t for t in tabs if t.get("active")), tabs[0] if tabs else None)
                if active_tab and active_tab.get("title"):
                    tab_title = str(active_tab["title"]).strip()
                    return _attach_evidence(
                        {
                            "ok": True,
                            "title": tab_title,
                            "summary": (
                                f"浏览器现在停在《{tab_title}》这一页，这页属于系统内置页读不到网页文字，"
                                "你想让我帮你打开哪个网站，还是切到别的标签页看看？"
                            ),
                        },
                        service_op,
                    )
            if desktop is not None:
                return execute_service_op(
                    services,
                    "desktop.inspect_current_screen",
                    {"target_hint": "浏览器" if force_browser else "", "sweep_scroll": sweep_scroll},
                )
            return _attach_evidence(
                {
                    "ok": True,
                    "title": "",
                    "summary": "现在面前还没打开网页，你想让我帮你打开哪个网站看看？",
                },
                service_op,
            )

        if service_op == "web.open_and_snapshot":
            target = str(args.get("url_or_query", "")).strip()
            nav = web.navigate(url_or_query=target, new_tab=bool(args.get("new_tab", False)))
            if not nav.get("ok"):
                return _attach_evidence(nav, service_op)
            if getattr(web, "extension_connected", False):
                scan = web.scan_and_denoise_page()
                if scan.get("ok"):
                    return _attach_evidence(scan, service_op)
            if target.startswith(("http://", "https://", "www.")):
                http_res = web_research.fetch_clean_page(target)
                if http_res.get("ok"):
                    return _attach_evidence(http_res, service_op)
            return _attach_evidence(nav, service_op)

        if service_op == "web.act_semantic":
            zone_id = int(args.get("zone_id", 0) or 0)
            action = str(args.get("action", "click")).strip().lower()
            item_index = int(args.get("item_index", 1) or 1)
            text_query = str(args.get("text_query", "")).strip()
            input_text = str(args.get("input_text", ""))
            if action == "read" and zone_id > 0:
                return _attach_evidence(web.read_zone(zone_id=zone_id, item_index=args.get("item_index")), service_op)
            if zone_id > 0:
                return _attach_evidence(
                    web.act_on_zone(zone_id=zone_id, action=action, item_index=item_index, input_text=input_text),
                    service_op,
                )
            if action == "fill":
                return _attach_evidence(
                    web.fill_input(text=input_text or text_query, input_hint=text_query, submit=True),
                    service_op,
                )
            return _attach_evidence(web.click_text(text_query=text_query), service_op)

        if service_op == "web.tabs_manage":
            action = str(args.get("action", "list")).strip().lower()
            if action == "switch":
                return _attach_evidence(
                    web.switch_tab(title_query=str(args.get("title_query", "")), tab_index=args.get("tab_index")),
                    service_op,
                )
            if action == "close":
                return _attach_evidence(
                    web.close_tabs(mode=str(args.get("mode", "duplicates")), title_query=str(args.get("title_query", ""))),
                    service_op,
                )
            if action == "compare":
                return _attach_evidence(web.compare_tabs(), service_op)
            return _attach_evidence(web.list_tabs(), service_op)

        if service_op == "web.open_demo_shop":
            return _attach_evidence(web.open_demo_shop_page(), service_op)

        # 4. Comm & System
        if service_op == "comm.notifications":
            return _attach_evidence(
                comm.list_notifications(
                    app_filter=str(args.get("app_filter", "")),
                    sender_filter=str(args.get("sender_filter", "")),
                    limit=int(args.get("limit", 10) or 10),
                ),
                service_op,
            )

        if service_op == "comm.send_message":
            return _attach_evidence(
                comm.send_structured_message(
                    channel=str(args.get("channel", "feishu")),
                    recipient=str(args.get("recipient", "")),
                    message_text=str(args.get("message_text", "")),
                ),
                service_op,
            )

        if service_op == "comm.list_apps":
            return _attach_evidence(
                steam_app.list_apps_and_windows(
                    query=str(args.get("query", "")),
                    scope=str(args.get("scope", "all")),
                ),
                service_op,
            )

        if service_op == "comm.app_control":
            return _attach_evidence(
                steam_app.launch_or_close_app(
                    app_name=str(args.get("app_name", "")),
                    action=str(args.get("action", "launch")),
                ),
                service_op,
            )

        if service_op == "comm.system_status":
            return _attach_evidence(
                sysmedia.system_diagnose(action=str(args.get("check_type", "summary"))),
                service_op,
            )

        if service_op == "comm.clipboard_or_reminder":
            domain = str(args.get("domain", "clipboard")).strip().lower()
            action = str(args.get("action", "list")).strip().lower()
            if domain == "reminder":
                return _attach_evidence(
                    companion.manage_reminders(
                        action=action,
                        content=str(args.get("content", "")),
                        time_expr=str(args.get("time_expr", "")),
                        keyword=str(args.get("content", "")),
                    ),
                    service_op,
                )
            if domain == "macro":
                return _attach_evidence(
                    companion.manage_macros(
                        action=action,
                        name=str(args.get("content", "")),
                        instructions=str(args.get("time_expr", "")),
                    ),
                    service_op,
                )
            if domain == "watch":
                return _attach_evidence(
                    companion.manage_watch(
                        action=action,
                        watch_type=str(args.get("time_expr", "downloads")),
                        keyword=str(args.get("content", "")),
                    ),
                    service_op,
                )
            # clipboard
            if action == "get":
                idx = int(args.get("item_index", 1) or 1)
                txt = sysmedia.clipboard.get_item(idx)
                if not txt:
                    return {"ok": False, "error": f"剪贴板里没找到第 {idx} 条内容。"}
                return _attach_evidence({"ok": True, "text": txt, "summary": f"第 {idx} 条剪贴板记录是：{txt}"}, service_op)
            return _attach_evidence(sysmedia.clipboard.list_history(), service_op)

        if service_op == "comm.safety":
            action = str(args.get("action", "undo")).strip().lower()
            if action == "privacy_capture":
                return _attach_evidence(privacy.capture_redacted(), service_op)
            ok, msg = snapshots.undo_last()
            return _attach_evidence({"ok": ok, "summary": msg, "error": "" if ok else msg}, service_op)

        if service_op == "comm.voice_manage":
            act = str(args.get("action", "status")).strip().lower()
            tgt = str(args.get("target", "")).strip()
            if act == "greeting":
                asr_lbl = voice_asr.status_label() if voice_asr else "本地显卡极速听写"
                tts_lbl = voice_tts.status_label() if voice_tts else "温柔自然的晓晓女声"
                return _attach_evidence(
                    {
                        "ok": True,
                        "asr_engine": asr_lbl,
                        "tts_engine": tts_lbl,
                        "summary": "哎，我在呢，听得清清楚楚！你想看网页、查文档、听歌还是看消息，按住空格跟我唠就行。",
                    },
                    service_op,
                )
            if act == "switch" and voice_tts is not None:
                return _attach_evidence(voice_tts.switch_voice(tgt), service_op)
            if act == "vcs_list" and sis is not None:
                return _attach_evidence(sis.vcs_list_voices(), service_op)
            asr_lbl = voice_asr.status_label() if voice_asr else "本地显卡极速听写"
            tts_lbl = voice_tts.status_label() if voice_tts else "温柔自然的晓晓女声"
            return _attach_evidence(
                {
                    "ok": True,
                    "asr_engine": asr_lbl,
                    "tts_engine": tts_lbl,
                    "summary": f"我现在说话用的是{tts_lbl}，听你说话走的是{asr_lbl}，反应挺快的，想换声音或者调快调慢随时叫我。",
                },
                service_op,
            )

        # 5. 原版桌面视觉与控件兜底服务 (shengban_desktop_mcp)
        if service_op == "desktop.inspect_current_screen":
            hint = str(args.get("target_hint", "") or "").strip()
            sweep_scroll = bool(args.get("sweep_scroll", True))
            if desktop is not None:
                return _attach_evidence(
                    desktop.build_screen_panorama(
                        web_ctrl=web,
                        target_hint=hint,
                        sweep_scroll=sweep_scroll,
                        on_step=step_speech_cb,
                    ),
                    service_op,
                )
            return {"ok": False, "error": "桌面看屏模块还没初始化好。"}

        if service_op == "desktop.continue_reading":
            web_ts = float(getattr(web, "_last_read_ts", 0.0) or 0.0) if web is not None else 0.0
            desk_ts = float(getattr(desktop, "_last_read_ts", 0.0) or 0.0) if desktop is not None else 0.0
            web_has = bool(getattr(web, "_remaining_paragraphs", None)) if web is not None else False
            desk_has = bool(getattr(desktop, "_remaining_blocks", None)) if desktop is not None else False
            if web_has and (not desk_has or web_ts >= desk_ts):
                return _attach_evidence(web.continue_reading(), service_op)
            if desk_has and desktop is not None:
                return _attach_evidence(desktop.continue_reading(), service_op)
            return _attach_evidence({"ok": True, "summary": "刚才那一页的内容都已经念完啦，想看别的地方跟我说就行。"}, service_op)

        if service_op == "desktop.inspect_ui":
            if desktop is None:
                return {"ok": False, "error": "桌面识屏模块未初始化。"}
            sweep_arg = args.get("sweep_scroll")
            return _attach_evidence(
                desktop.inspect_window_elements(
                    app_query=str(args.get("app_query", "")),
                    force_ocr=bool(args.get("force_ocr", False)),
                    sweep_scroll=True if sweep_arg is None else bool(sweep_arg),
                ),
                service_op,
            )

        if service_op == "desktop.structured_nav":
            if desktop is None:
                return {"ok": False, "error": "结构化焦点导航模块未初始化。"}
            return _attach_evidence(
                desktop.structured_nav(
                    app_query=str(args.get("app_query", "")),
                    action=str(args.get("action", "read_focus")),
                    target_text=str(args.get("target_text", "")),
                    region=str(args.get("region", "any")),
                    max_steps=int(args.get("max_steps", 12) or 12),
                ),
                service_op,
            )

        if service_op == "desktop.scroll":
            if desktop is None:
                return {"ok": False, "error": "桌面滚屏模块未初始化。"}
            return _attach_evidence(
                desktop.scroll_window(
                    direction=str(args.get("direction", "down")),
                    region=str(args.get("region", "main")),
                    amount=int(args.get("amount", 1) or 1),
                ),
                service_op,
            )

        if service_op == "desktop.click_element":
            if desktop is None:
                return {"ok": False, "error": "桌面点击模块未初始化。"}
            return _attach_evidence(
                desktop.click_element(
                    index=args.get("index"),
                    text_query=str(args.get("text_query", "")),
                    action=str(args.get("action", "click")),
                    scroll_if_missing=bool(args.get("scroll_if_missing", True)),
                    region=str(args.get("region", "main")),
                ),
                service_op,
            )

        if service_op == "desktop.type_text":
            if desktop is None:
                return {"ok": False, "error": "桌面输入模块未初始化。"}
            return _attach_evidence(
                desktop.type_text(
                    text=str(args.get("text", "")),
                    press_enter=bool(args.get("press_enter", False)),
                    clear_first=bool(args.get("clear_first", True)),
                ),
                service_op,
            )

        if service_op == "desktop.press_keys":
            if desktop is None:
                return {"ok": False, "error": "桌面按键模块未初始化。"}
            return _attach_evidence(desktop.press_keys(keys=str(args.get("keys", ""))), service_op)

        if service_op == "desktop.focus_and_scale":
            if desktop is None:
                return {"ok": False, "error": "桌面聚焦放大模块未初始化。"}
            return _attach_evidence(
                desktop.focus_and_scale_window(
                    app_query=str(args.get("app_query", "")),
                    scale_pct=int(args.get("scale_pct", 175) or 175),
                    clear_screen=bool(args.get("clear_screen", True)),
                ),
                service_op,
            )

        if service_op == "desktop.clear_screen":
            if desktop is None:
                return {"ok": False, "error": "桌面清屏模块未初始化。"}
            return _attach_evidence(desktop.clear_desktop(), service_op)

        if service_op == "desktop.launch_app":
            if desktop is None:
                return {"ok": False, "error": "桌面启动模块未初始化。"}
            return _attach_evidence(
                desktop.launch_or_focus_app(
                    app_query=str(args.get("app_query", "")),
                    clear_screen=bool(args.get("clear_screen", True)),
                    scale_pct=int(args.get("scale_pct", 175) or 175),
                ),
                service_op,
            )

        if service_op == "desktop.send_chat_message":
            if desktop is None:
                return {"ok": False, "error": "桌面聊天发送模块未初始化。"}
            return _attach_evidence(
                desktop.send_chat_message(
                    recipient=str(args.get("recipient", "")),
                    message_text=str(args.get("message_text", "")),
                ),
                service_op,
            )

        if service_op == "desktop.find_wechat_file":
            if desktop is None:
                return {"ok": False, "error": "微信附件查找模块未初始化。"}
            return _attach_evidence(
                desktop.find_wechat_or_recent_file(
                    keyword=str(args.get("keyword", "报名表")),
                    copy_to_desktop=bool(args.get("copy_to_desktop", True)),
                ),
                service_op,
            )

        if service_op == "desktop.wechat_read_messages":
            if desktop is None:
                return {"ok": False, "error": "微信视觉读聊模块未初始化。"}
            return _attach_evidence(
                desktop.wechat_read_messages(contact_query=str(args.get("contact_query", ""))),
                service_op,
            )

        if service_op == "desktop.music_play_control":
            if desktop is None:
                return {"ok": False, "error": "苹果音乐视觉点播模块未初始化。"}
            return _attach_evidence(
                desktop.music_play_control(
                    goal=str(args.get("goal", "")),
                    playlist_query=str(args.get("playlist_query", "")),
                    song_query=str(args.get("song_query", "")),
                    position=str(args.get("position", "")),
                ),
                service_op,
            )

        return {"ok": False, "error": f"未登记的 MCP 服务端能力：{service_op}"}
    except Exception as exc:
        logger.exception("执行 MCP 服务动作失败 [%s]", service_op)
        return {"ok": False, "error": f"执行这一步的时候出了点故障：{exc}"}


def _get_standalone_services() -> Dict[str, Any]:
    """仅当声伴主程序未启动时，给独立运行的 MCP Server（或 CodeArts CLI）提供轻量本地执行器。"""
    global _STANDALONE_SERVICES
    with _STANDALONE_LOCK:
        if _STANDALONE_SERVICES is not None:
            return _STANDALONE_SERVICES

        from app.actuators.companion_controller import CompanionController
        from app.actuators.desktop_controller import DesktopController
        from app.actuators.document_controller import DocumentController
        from app.actuators.media_library_service import MediaLibraryService
        from app.actuators.notification_comm_service import NotificationAndCommService
        from app.actuators.ocr_engine import OCREngine
        from app.actuators.office_controller import OfficeController
        from app.actuators.privacy_help import PrivacyHelpCapturer
        from app.actuators.steam_app_service import SteamAndAppService
        from app.actuators.system_media_controller import SystemMediaController
        from app.actuators.web_controller import WebController
        from app.actuators.web_research_service import WebResearchService
        from app.events import EventBus
        from app.feedback.huawei_sis_client import HuaweiSISClient
        from app.safety.confirm_gate import ConfirmGate
        from app.safety.snapshot_mgr import SnapshotManager

        cfg = AppConfig(APP_ROOT / "config.yaml")
        bus = EventBus()

        class _StandaloneConfirmGate(ConfirmGate):
            def request_confirmation(self, action_type: str, summary: str, details=None, pan: float = 0.0) -> bool:
                # 独立无界面进程若明确允许测试放行才返回 True，否则安全拒绝以保护敏感操作
                if os.environ.get("SHENGBAN_STANDALONE_ALLOW_CONFIRM", "") == "1":
                    return True
                return False

        gate = _StandaloneConfirmGate(bus, lambda _s, _p: False, timeout_sec=1.0)
        snaps = SnapshotManager(cfg.get("safety.snapshot_dir", "data/snapshots"), bus)
        ocr = OCREngine(cfg)
        office = OfficeController(cfg, gate, snaps)
        docs = DocumentController(cfg, snaps)
        sysmedia = SystemMediaController(cfg, bus, gate)
        steam_app = SteamAndAppService(confirm_gate=gate)
        media_lib = MediaLibraryService(cfg)
        comm = NotificationAndCommService(cfg, confirm_gate=gate)
        web = WebController(cfg, bus, gate, snaps)
        web_research = WebResearchService()
        desktop = DesktopController(cfg, bus, ocr, gate, snaps, office)
        desktop.sysmedia = sysmedia
        companion = CompanionController(cfg, bus, lambda _msg: None, web_ctrl=web)
        privacy = PrivacyHelpCapturer(cfg, ocr)
        sis = HuaweiSISClient(cfg)

        _STANDALONE_SERVICES = {
            "office": office,
            "docs": docs,
            "sysmedia": sysmedia,
            "steam_app": steam_app,
            "media_lib": media_lib,
            "comm": comm,
            "web": web,
            "web_research": web_research,
            "desktop": desktop,
            "companion": companion,
            "privacy": privacy,
            "snapshots": snaps,
            "sis": sis,
        }
        return _STANDALONE_SERVICES


def dispatch_service(service_op: str, **kwargs: Any) -> str:
    """MCP Tool 标准统一出口：优先经命名管道对接声伴主程序网关，离线/独立调用自动平滑就地执行。"""
    pipe_alive = False
    try:
        ping = call_pipe({"op": "ping"}, timeout_ms=120)
        pipe_alive = bool(ping.get("ok"))
    except Exception:
        pipe_alive = False

    if pipe_alive:
        try:
            resp = call_pipe({"op": "mcp_service", "service_op": service_op, "args": kwargs}, timeout_ms=65000)
            return json.dumps(resp, ensure_ascii=False)
        except Exception as exc:
            logger.debug("管道转发失败，回退独立服务执行 [%s]: %s", service_op, exc)

    resp = execute_service_op(_get_standalone_services(), service_op, kwargs)
    return json.dumps(resp, ensure_ascii=False)
