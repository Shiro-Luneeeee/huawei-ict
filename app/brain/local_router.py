"""本地直连自然语言意图路由引擎（零配置即可全流程实测三大场景，复用同一套工具、双震拦截与快照机制）。

当 CodeArts CLI 尚未配置华为云 AK/SK 或处于离线测试环境时，自动承接自然中文口语指令，
保证用户开箱按住空格即可完整体验：
- 场景 1：办公查表核算 + 双震拦截写 Word 汇总 + 核验撤回
- 场景 2：网页去噪 + 1/2/3 号直连操作 + 熟路模板 + 结算双震拦截
- 场景 3：桌面窗口置顶放大 + UIA/OCR 双层控窗 + 微信附件定位 + 隐私打码截图求助
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

from app.events import strip_emoji

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

# 常见中文拆字/偏旁部首谐音精确还原库（专治语音识别中文姓名与联系人同音歧义）
_RADICAL_CHAR_MAP = {
    ("山丘", "qiu"): "丘", ("山秋", "qiu"): "丘", ("丘陵", "qiu"): "丘",
    ("耳朵", "qiu"): "邱", ("双耳", "qiu"): "邱", ("耳旁", "qiu"): "邱", ("丘壑", "丘"): "丘",
    ("宝盖", "hong"): "宏", ("宏大", "hong"): "宏", ("宏观", "hong"): "宏", ("宏伟", "hong"): "宏",
    ("三点水", "hong"): "洪", ("洪水", "hong"): "洪", ("洪亮", "hong"): "洪",
    ("鸟字", "hong"): "鸿", ("鸿雁", "hong"): "鸿", ("鸿运", "hong"): "鸿",
    ("红火", "hong"): "红", ("绞丝", "hong"): "红",
    ("金字", "ming"): "铭", ("铭记", "ming"): "铭", ("铭文", "ming"): "铭", ("座右铭", "ming"): "铭",
    ("日月", "ming"): "明", ("光明", "ming"): "明", ("明文", "ming"): "明", ("明白", "ming"): "明",
    ("夕阳", "ming"): "名", ("名字", "ming"): "名", ("姓名", "ming"): "名",
    ("冥想", "ming"): "冥",
    ("语言", "yan"): "言", ("言字", "yan"): "言", ("发言", "yan"): "言",
    ("盐巴", "yan"): "盐", ("食盐", "yan"): "盐", ("海盐", "yan"): "盐",
    ("颜料", "yan"): "颜", ("颜色", "yan"): "颜",
    ("严格", "yan"): "严", ("严厉", "yan"): "严",
    ("射箭", "she"): "射", ("射击", "she"): "射", ("发射", "she"): "射",
    ("社会", "she"): "社", ("示字", "she"): "社", ("社区", "she"): "社",
    ("设计", "she"): "设", ("设备", "she"): "设",
    ("蛇", "she"): "蛇",
    ("张弓", "zhang"): "张", ("弓长", "zhang"): "张",
    ("十八子", "li"): "李", ("木子", "li"): "李",
    ("三横", "wang"): "王",
    ("古月", "hu"): "胡",
    ("口天", "wu"): "吴",
    ("草头", "huang"): "黄",
    ("双木", "lin"): "林",
    ("双人", "xu"): "徐",
    ("立早", "zhang"): "章",
    ("耳东", "chen"): "陈",
    ("子小", "sun"): "孙",
    ("文刀", "liu"): "刘", ("卯金", "liu"): "刘",
    ("言午", "xu"): "许",
    ("免", "tu"): "兔",
    ("走之", "zhao"): "赵",
}


def _pinyin_of(ch: str) -> str:
    try:
        from pypinyin import lazy_pinyin
        res = lazy_pinyin(ch, errors="default")
        return res[0].lower() if res else ch.lower()
    except Exception:
        return ch.lower()


def resolve_char_from_clue(target_char: str, clue_clause: str) -> str:
    """根据用户口述的偏旁/组词说明还原正确汉字（如 “宝盖头的红”->宏，“山秋的秋”->丘）。"""
    clause = clue_clause.strip()
    t_py = _pinyin_of(target_char)
    for (kw, py), real_ch in _RADICAL_CHAR_MAP.items():
        if kw in clause and (py == t_py or real_ch == target_char):
            return real_ch
    # 如果用户口述里某个词包含与目标字同音且不是纯助词的字（如 “语言的言”、“射箭的射”），直接提取
    before_de = clause.split("的")[0] if "的" in clause else clause
    for ch in before_de:
        if "\u4e00" <= ch <= "\u9fff" and _pinyin_of(ch) == t_py and ch != target_char:
            # 排除常见误听助字“秋”（山秋除外）
            if not (ch == "秋" and t_py == "qiu"):
                return ch
    return target_char


def resolve_name_from_clarification(raw_name: str, clarification: str) -> str:
    """将用户按分句拆字纠正还原成准确姓名/联系人名（如 “邱鸿铭” + “山秋的秋,宝盖头的红,金字旁的名” -> “丘宏铭”）。"""
    clauses = [c.strip() for c in re.split(r"[，,。；;、\s]+", clarification.strip()) if c.strip()]
    out_chars = list(raw_name.strip())
    if not out_chars:
        # 找不到原始名时直接按拆字词句逐字提取（如 “语言的言，射箭的射” -> “言射”）
        extracted: List[str] = []
        for cl in clauses:
            hit = None
            for (kw, _py), real_ch in _RADICAL_CHAR_MAP.items():
                if kw in cl:
                    hit = real_ch
                    break
            if not hit and "的" in cl:
                after = cl.split("的")[-1].strip()
                if after and "\u4e00" <= after[-1] <= "\u9fff":
                    hit = resolve_char_from_clue(after[-1], cl)
            if hit:
                extracted.append(hit)
        return "".join(extracted)

    # 先按每条拆字说明里的目标音匹配原姓名中的第 idx 位汉字
    used_idx = set()
    for cl in clauses:
        # 找这一句尾部说的那个参照字（比如 “那个红” 里的 “红”）
        zh_chars = [c for c in cl if "\u4e00" <= c <= "\u9fff"]
        if not zh_chars:
            continue
        tail_ch = zh_chars[-1]
        tail_py = _pinyin_of(tail_ch)
        best_i = None
        for i, orig_ch in enumerate(out_chars):
            if i in used_idx:
                continue
            if orig_ch == tail_ch or _pinyin_of(orig_ch) == tail_py:
                best_i = i
                break
        if best_i is None:
            for i in range(len(out_chars)):
                if i not in used_idx:
                    best_i = i
                    break
        if best_i is not None:
            used_idx.add(best_i)
            out_chars[best_i] = resolve_char_from_clue(tail_ch, cl)
    return "".join(out_chars)


def _extract_number(text: str, pattern: str) -> Optional[int]:
    m = re.search(pattern, text)
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    return _CN_NUM.get(raw)


class LocalFallbackRouter:
    """直接调度本地 MCP 工具执行器，实时产生阶段进度流、多轮追问状态与真实结果核验。"""

    def __init__(self, tool_executor: Callable[[str, Dict[str, Any]], Dict[str, Any]]) -> None:
        self.exec_tool = tool_executor
        self._last_excel_result: Optional[Dict[str, Any]] = None
        self._pending_state: Optional[Dict[str, Any]] = None

    def clear_pending(self) -> None:
        self._pending_state = None

    @staticmethod
    def _is_explicit_topic_switch(text: str) -> bool:
        return bool(
            re.search(
                r"(?:关闭|关掉|打开|启动|打开浏览器|打开微信|打开苹果音乐|打开\s*steam|搜|去起点|播放|创建.*文档)",
                text,
                re.IGNORECASE,
            )
        )

    @staticmethod
    def _is_foreground_browser() -> bool:
        try:
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            t = (win32gui.GetWindowText(hwnd) or "").lower()
            return "chrome" in t or "edge" in t or "firefox" in t
        except Exception:
            return False

    def _run_pre_closes(self, text: str, on_stage: Callable[[str], None]) -> None:
        """执行一句多意图里的前置关闭动作（如 '关闭微信，打开苹果音乐' 或 '关掉网页，打开微信'）。"""
        for pat, target in (
            (r"(?:关闭|关掉|退出)\s*(?:微\s*信|wechat)", "微信"),
            (r"(?:关闭|关掉|退出)\s*(?:苹\s*果\s*音\s*乐|音乐|apple\s*music)", "Apple Music"),
            (r"(?:关闭|关掉|退出)\s*(?:网\s*页|浏\s*览\s*器|chrome)", "Chrome"),
            (r"(?:关闭|关掉|退出)\s*steam", "Steam"),
        ):
            if re.search(pat, text, re.IGNORECASE):
                on_stage(f"先把{target}关掉")
                self.exec_tool("desktop_close_app", {"app_query": target})

    def try_structured_goal(
        self,
        utterance: str,
        on_stage: Callable[[str], None],
        is_cancelled: Callable[[], bool],
    ) -> Optional[Dict[str, Any]]:
        """高频明确目标 1 步直连闭环（不触发云端死循环与工具搜索等待），同时承接多轮追问状态。"""
        text = strip_emoji(utterance).strip()
        if not text:
            return None

        # A. 承接上一轮追问状态（除非用户明显切到另一个完全不同的任务）
        if self._pending_state is not None and not self._is_explicit_topic_switch(text):
            st = self._pending_state
            st_type = st.get("type")

            if st_type == "ai_question":
                self._pending_state = None
                q = re.sub(r"^(?:我想问|请问|问一下|帮我问)[:：，,\s]*", "", text).strip("。！？!? ")
                if q:
                    on_stage("正把你的问题发给 Gemini，等它回答完念给你听")
                    return self.exec_tool("web_ask_ai", {"site": st.get("site", "gemini"), "question": q})

            elif st_type == "doc_confirm":
                # 支持偏旁说明（"山丘的丘,宝盖头的红,金字旁的名"）或显式放行
                if any(k in text for k in ("的", "旁", "头", "底", "山丘", "山秋", "宝盖", "金字", "三点水", "就直接", "没错", "写吧")):
                    self._pending_state = None
                    real_name = st.get("name", "")
                    if not any(k in text for k in ("没错", "直接写", "就是这个")):
                        real_name = resolve_name_from_clarification(real_name, text)
                    school = st.get("school", "")
                    sid = st.get("student_id", "")
                    title = st.get("title", "个人信息")
                    lines = []
                    if real_name:
                        lines.append(f"姓名：{real_name}")
                    if school:
                        lines.append(f"大学：{school}")
                    if sid:
                        lines.append(f"学号：{sid}")
                    body = "\n".join(lines) or st.get("body", "")
                    on_stage(f"名字核对准了，正把{real_name}的信息写进桌面文档")
                    res = self.exec_tool(
                        "doc_create_clean",
                        {
                            "title": title,
                            "sections_json": [{"heading": title, "content": body}],
                            "filename": title,
                            "save_dir": "desktop",
                        },
                    )
                    if res.get("ok"):
                        return {
                            **res,
                            "summary": (
                                f"核对清楚啦！已经把姓名{real_name}"
                                + (f"、学校{school}" if school else "")
                                + (f"、学号{sid}" if sid else "")
                                + f"，工工整整写进桌面的《{res.get('filename', title + '.docx')}》存好了。"
                            ),
                        }
                    return res

            elif st_type == "wechat_confirm":
                cands = st.get("candidates") or []
                is_confirm_pick = any(k in text for k in ("点开", "打开", "是的", "对的", "就是他", "就是它", "行", "看吧"))
                if is_confirm_pick and cands:
                    self._pending_state = None
                    return self.exec_tool("wechat_read_messages", {"contact_query": cands[0]})
                if "的" in text or len(text) <= 18:
                    self._pending_state = None
                    resolved = resolve_name_from_clarification("", text) or text.strip("。！？!? ")
                    on_stage(f"按你说的{resolved}再去微信列表找一找")
                    return self.exec_tool("wechat_read_messages", {"contact_query": resolved})

        # B. 显式前置关闭动作（如有）
        has_pre_close = bool(re.search(r"(?:关闭|关掉|退出)", text))
        if has_pre_close:
            self._run_pre_closes(text, on_stage)
            if is_cancelled():
                return {"ok": False, "cancelled": True, "error": "好，我停下来了。"}
            # 若整句话只说了关掉某个软件而没有后续目标，直接圆满交差
            if not re.search(r"(?:打开|去|搜|放|播|问|看|查|建|写|念)", text):
                return {"ok": True, "summary": "已经帮你按要求关掉啦。"}

        # T1. 当前页面 / 屏幕感知
        if (
            any(k in text for k in ("页面有什么", "网页有什么", "网页上有什么", "当前页面", "屏幕上有什么", "现在有什么", "界面有什么", "界面上有啥", "界面有啥", "页面有啥"))
            and not any(k in text for k in ("微信", "苹果音乐", "steam", "起点", "gemini"))
        ):
            on_stage("正看一眼现在前面这个画面有什么")
            if ("网页" in text or self._is_foreground_browser()):
                web_res = self.exec_tool("web_scan_zones", {})
                if web_res.get("ok"):
                    return web_res
            return self.exec_tool("desktop_inspect_ui", {"app_query": "", "force_ocr": False, "sweep_scroll": False})

        # T2. 苹果音乐歌单 / 单曲 / 最后一首 / 第一首播放
        if (
            any(k in text.lower() for k in ("苹果音乐", "apple music", "歌单"))
            or (any(k in text for k in ("最后一首", "第一首")) and any(k in text for k in ("放", "播", "听")))
        ):
            playlist = ""
            m_pl = re.search(
                r"(?:播放|放|打开)\s*([A-Za-z0-9\u4e00-\u9fff _-]{2,24}?)\s*(?:的?歌单|列表)",
                text,
                re.IGNORECASE,
            )
            if m_pl:
                playlist = m_pl.group(1).strip("的 ")
            if not playlist:
                m_fav = re.search(r"(?:我最喜欢的|我喜欢的|喜爱)\s*歌单", text)
                if m_fav:
                    playlist = "喜爱歌曲"
            if not playlist:
                m_eng = re.search(r"\b(systemo|system\s*small)\b", text, re.IGNORECASE)
                if m_eng:
                    playlist = m_eng.group(1)
            pos = ""
            if any(k in text for k in ("最后一首", "最后1首", "最新添加", "最底")):
                pos = "last"
            elif any(k in text for k in ("第一首", "第1首")):
                pos = "first"

            song_q = ""
            m_song = re.search(r"《([^》]+)》", text)
            if m_song and "歌单" not in text[m_song.end() : m_song.end() + 4]:
                song_q = m_song.group(1).strip()

            if playlist or pos or song_q:
                on_stage("正进苹果音乐帮你找歌开播")
                return self.exec_tool(
                    "music_play_control",
                    {"goal": text, "playlist_query": playlist, "song_query": song_q, "position": pos},
                )

        # T3. Chrome 起点小说搜书并读第一章
        if (
            ("起点" in text and re.search(r"(?:搜|找|看|读|念|打开)", text))
            or (any(k in text for k in ("冬日重现", "第一章")) and any(k in text for k in ("小说", "念", "读", "起点")))
        ):
            book = ""
            m_book = re.search(r"(?:搜|搜索|找|看|打开)\s*《?([\u4e00-\u9fffA-Za-z0-9]{2,18})》?(?:的?第|，|,|\s|$)", text)
            if m_book:
                cand = m_book.group(1)
                for bad in ("起点小说", "起点中文网", "起点", "小说"):
                    cand = cand.replace(bad, "")
                book = cand.strip()
            if "冬日重现" in text:
                book = "冬日重现"
            if book:
                on_stage(f"正在谷歌浏览器打开起点搜《{book}》")
                return self.exec_tool("web_read_novel", {"book_name": book, "chapter_query": "第一章"})

        # T4. Chrome 网页 Gemini 问答（缺问题追问 / 带问题提并读完）
        if "gemini" in text.lower():
            q = ""
            # 判断是不是明确带上了问句内容，而非只说“跟 Gemini 问一个问题”
            is_empty_ask = bool(re.search(r"问(?:一?个)?问题\s*[。！？!?]*$", text))
            if not is_empty_ask:
                m_q = re.search(r"(?:问(?:它|一下|一句)?|提问|搜索?)\s*[:：，,]?\s*(.+)$", text)
                if m_q:
                    cand_q = m_q.group(1).strip("。！？!? ")
                    if cand_q and not re.match(r"^(?:一?个?问题|件事)$", cand_q):
                        q = cand_q
            on_stage("正用谷歌浏览器打开 Gemini")
            res = self.exec_tool("web_ask_ai", {"site": "gemini", "question": q})
            if res.get("need_question"):
                self._pending_state = {"type": "ai_question", "site": "gemini"}
            return res

        # T5. 微信查看指定联系人最新聊天记录（严防搜一搜与左右混串）
        m_wx = re.search(
            r"(?:我和|和|跟)\s*([^\s，。！？的]{1,14}?)\s*(?:的?(?:聊天|对话|消息)(?:记录|内容)?|聊了什么)",
            text,
        )
        if m_wx and not any(k in text for k in ("发消息", "发微信", "发一条", "发送")):
            contact = m_wx.group(1).strip("的 ")
            if contact:
                on_stage(f"正进微信列表找一下和{contact}的聊天")
                res = self.exec_tool("wechat_read_messages", {"contact_query": contact})
                if res.get("need_confirm_name") or res.get("need_login") or (res.get("ok") and not res.get("found")):
                    self._pending_state = {
                        "type": "wechat_confirm",
                        "queried": contact,
                        "candidates": res.get("candidates") or [],
                    }
                return res

        # T6. 口述新建 Word 文档（个人信息 + 中文姓名先拆字确认）
        if any(k in text.lower() for k in ("word", "文档")) and any(k in text for k in ("建", "创建", "生成", "新建", "写")):
            m_name = re.search(r"(?:名字|姓名)(?:是|叫)\s*([\u4e00-\u9fff]{2,4})", text)
            m_school = re.search(r"(?:大学|学校|就读|在)\s*(?:是|为|叫)?\s*([\u4e00-\u9fff]{3,16}(?:大学|学院|中学|学校))", text)
            m_sid = re.search(r"(?:学号)\s*(?:是|为)?\s*([A-Za-z]?\s*\d{4,14})", text)
            if m_name or m_school or m_sid:
                raw_name = m_name.group(1).strip() if m_name else ""
                school = m_school.group(1).strip() if m_school else ""
                sid = re.sub(r"\s+", "", m_sid.group(1)) if m_sid else ""
                title = "个人信息" if "个人信息" in text or (raw_name and sid) else (raw_name or "个人文档")
                # 仅当同一句话里明确出现了拆偏旁/组词标志才算已说明（严禁泛型“的X”误中“我的大学”！）
                tail_text = text[text.find(raw_name) + len(raw_name):] if (raw_name and raw_name in text) else ""
                already_explained = bool(
                    re.search(
                        r"(?:耳刀|耳朵|双耳|单人|双人|三点水|宝盖|金字|木字|草头|草字|言字|绞丝|山丘|山秋|哪个[\u4e00-\u9fff]|[\u4e00-\u9fff]是[\u4e00-\u9fff]{2,5}的[\u4e00-\u9fff])",
                        tail_text,
                    )
                )
                if raw_name and not already_explained:
                    self._pending_state = {
                        "type": "doc_confirm",
                        "title": title,
                        "name": raw_name,
                        "school": school,
                        "student_id": sid,
                    }
                    ch_hints = "、".join(f"哪个{ch}" for ch in raw_name)
                    known_parts = []
                    if school:
                        known_parts.append(f"学校{school}")
                    if sid:
                        known_parts.append("学号")
                    known_str = f"你的{'和'.join(known_parts)}我都先记下啦。" if known_parts else ""
                    return {
                        "ok": True,
                        "need_confirm": True,
                        "summary": (
                            f"好呀，{known_str}就是怕语音里同音字把名字写错，"
                            f"写进文档前我想先跟你对一下：{raw_name}这三个字分别是{ch_hints}呀？比如按偏旁或者组个词跟我说一声就行。"
                        ),
                    }
                # 如无歧义中文人名，直接生成文档
                lines = []
                if raw_name:
                    lines.append(f"姓名：{raw_name}")
                if school:
                    lines.append(f"大学：{school}")
                if sid:
                    lines.append(f"学号：{sid}")
                return self.exec_tool(
                    "doc_create_clean",
                    {
                        "title": title,
                        "sections_json": [{"heading": title, "content": "\n".join(lines)}],
                        "filename": title,
                        "save_dir": "desktop",
                    },
                )

        # T7. Steam 游戏库读取（兼容上一轮已打开 Steam 后直接问“你看一下我有什么游戏”）
        is_steam_context = False
        if any(k in text for k in ("有什么游戏", "有哪些游戏", "我的游戏", "游戏库")):
            try:
                import win32gui
                fg_t = (win32gui.GetWindowText(win32gui.GetForegroundWindow()) or "").lower()
                is_steam_context = ("steam" in fg_t) or ("steam" in (utterance or "").lower())
            except Exception:
                is_steam_context = False
            if not is_steam_context:
                wins_res = self.exec_tool("desktop_list_windows", {})
                is_steam_context = any("steam" in str(w.get("title", "")).lower() for w in (wins_res.get("windows") or []))
        if ("steam" in text.lower() and any(k in text for k in ("游戏", "库", "看看有", "有什么", "哪些"))) or is_steam_context:
            on_stage("正打开 Steam 点进游戏库看看")
            return self.exec_tool("steam_list_games", {})

        return None

    def route_and_execute(
        self,
        utterance: str,
        on_stage: Callable[[str], None],
        is_cancelled: Callable[[], bool],
    ) -> Dict[str, Any]:
        text = strip_emoji(utterance).strip()
        if not text:
            return {"ok": False, "error": "刚刚没听清你说的话，你按住空格再说一遍就行。"}

        # 0. 日常打招呼 / 连通试麦
        if any(k in text for k in ("你好", "您好", "在吗", "听得到", "听得见", "测试麦克风")) and len(text) <= 12:
            return {
                "ok": True,
                "summary": "我在呢，听得可清楚啦。你想看现在页面、听小说、找微信还是放首歌，直接跟我说就行。",
            }

        # 优先跑统一的高可靠结构化闭环
        structured = self.try_structured_goal(text, on_stage, is_cancelled)
        if structured is not None:
            return structured

        # 0.1 撤回 / 回退上一步
        if any(k in text for k in ("撤回", "回滚", "退回上一步", "撤销刚才")):
            on_stage("正在恢复上一步操作快照")
            return self.exec_tool("undo_last_action", {})

        # 0.5 隐私打码脱敏截图求助
        if any(k in text for k in ("求助", "脱敏", "打码截图", "发给亲友", "验证码看不清")):
            on_stage("正在扫描屏幕密码框与隐私信息并生成脱敏图")
            return self.exec_tool("privacy_redacted_capture", {})

        # 0.8 通用“现在页面/屏幕上有什么”：优先扫网页去噪编号，未连扩展则自动切桌面双层控窗识别
        if any(k in text for k in ("页面有什么", "网页有什么", "当前页面", "屏幕上有什么", "现在有什么", "界面有什么")):
            on_stage("正在分析当前活动页面内容")
            web_res = self.exec_tool("web_scan_zones", {})
            if web_res.get("ok"):
                return web_res
            on_stage("浏览器未连接插件，正在直接识别当前桌面活动窗口")
            return self.exec_tool("desktop_inspect_ui", {"app_query": "", "force_ocr": False})

        # 1. 场景一：办公查表核算 & 写入 Word 汇总
        if any(k in text for k in ("报销", "差旅", "表格", "核算", "总额", "合计", "汇总")):
            return self._handle_office(text, on_stage, is_cancelled)

        # 1.9 网页直接跳网址 / 站点内搜
        m_nav = re.search(r"(?:打开网页|打开网站|去网页|去)\s*([^\s，。！？]{2,30})", text)
        if m_nav and any(k in text for k in ("网址", "网站", "网页", "起点", "b站", "百度", "gemini")):
            return self.exec_tool("web_navigate", {"url_or_query": m_nav.group(1)})

        # 2. 场景二：网页去噪、打开演示页、1/2/3号直连操作
        if any(k in text for k in ("购物测试", "演示网页", "网购测试", "测试购物")):
            on_stage("正在浏览器打开网购测试页")
            return self.exec_tool("web_open_demo_shop", {})

        if any(k in text for k in ("去广告", "扫描网页", "整理页面", "看网页", "去噪", "分析网页", "看看这个网页")):
            on_stage("正在滤除页面弹窗并整理分区编号")
            return self.exec_tool("web_scan_zones", {})

        # 网页直接搜索（例如：“在1号搜抽纸” / “搜一下抽纸”）
        m_search = re.search(r"(?:在\s*[1一]\s*号)?(?:搜索?|查一下|找一下商品)\s*[:：]?\s*([^\s，。！？]+)", text)
        if m_search and not any(k in text for k in ("微信", "工作群", "报名表", "文件")):
            kw = m_search.group(1)
            on_stage(f"正在 1 号搜索框检索“{kw}”")
            return self.exec_tool("web_act_zone", {"zone_id": 1, "action": "fill", "item_index": 1, "input_text": kw})

        # 网页结算/支付/下单敏感操作演示
        if any(k in text for k in ("结算", "下单", "立即购买", "去支付", "提交订单", "付款")):
            on_stage("正在定位网页结算操作区")
            return self.exec_tool("web_act_zone", {"zone_id": 4, "action": "click", "item_index": 1})

        # 网页编号分区读取或点击（“进2号第一件看规格”、“看2号”、“点3号第2项”）
        zone_num = _extract_number(text, r"([1-9一二两三四五六七八九])\s*号")
        if zone_num is not None:
            item_num = _extract_number(text, r"第\s*([1-9一二两三四五六七八九十]+)\s*[件项个条]?")
            if any(k in text for k in ("点", "选", "进入", "打开", "下单", "买")):
                if any(k in text for k in ("看规格", "看详情", "读", "价格")):
                    on_stage(f"正在读取 {zone_num} 号分区详情")
                    return self.exec_tool("web_read_zone", {"zone_id": zone_num, "item_index": item_num or 1})
                # 若网页扩展已连接走网页点击，否则走桌面元素点击
                on_stage(f"正在直连点击 {zone_num} 号目标")
                res = self.exec_tool("web_act_zone", {"zone_id": zone_num, "action": "click", "item_index": item_num or 1})
                if not res.get("ok") and "扩展未连接" in str(res.get("error", "")):
                    return self.exec_tool("desktop_click_element", {"index": zone_num})
                return res
            on_stage(f"正在读取 {zone_num} 号分区内容")
            return self.exec_tool("web_read_zone", {"zone_id": zone_num, "item_index": item_num})

        # 3. 场景三：电脑微信找群文件 / 桌面软件置顶放大与双层识别
        if any(k in text for k in ("报名表", "附件", "工作群")) or ("找" in text and "文件" in text):
            on_stage("正在定位微信与本地最新文件附件")
            kw = "报名表"
            m_kw = re.search(r"找(?:一下)?(?:工作群)?(?:刚发的)?([^\s，。！？]{2,12})", text)
            if m_kw:
                cand = m_kw.group(1).replace("文件", "").replace("附件", "").strip()
                if cand:
                    kw = cand
            # 若微信窗口已打开，先置顶放大至 175%
            self.exec_tool("desktop_focus_and_scale", {"app_query": "微信", "scale_pct": 175})
            if is_cancelled():
                return {"ok": False, "cancelled": True, "error": "已中断"}
            return self.exec_tool("desktop_find_wechat_file", {"keyword": kw, "copy_to_desktop": True})

        if any(k in text for k in ("返回桌面", "回到桌面", "清屏", "清理桌面", "收起窗口", "最小化所有")):
            on_stage("正在收起无关窗口清理桌面")
            return self.exec_tool("desktop_clear_screen", {})

        if any(k in text for k in ("打开", "启动", "唤醒", "置顶", "放大", "切到", "切换到")):
            app_name = self._guess_app_name(text)
            if not app_name:
                m_open = re.search(r"(?:打开|启动|唤醒|切换到?)\s*([^\s，。！？]{2,10})", text)
                if m_open:
                    app_name = m_open.group(1).replace("软件", "").replace("窗口", "").strip()
            if app_name and not any(k in text for k in ("网页", "测试页", "购物", "第", "号")):
                on_stage(f"正在清屏并打开《{app_name}》")
                return self.exec_tool("desktop_launch_app", {"app_query": app_name, "clear_screen": True, "scale_pct": 175})

        if any(k in text for k in ("识别窗口", "识别当前", "看看屏幕", "读一下当前窗口", "ocr", "OCR", "有哪些按钮", "扫描窗口", "读全")):
            app_name = self._guess_app_name(text)
            force_ocr = ("ocr" in text.lower()) or ("视觉" in text) or ("文字识别" in text)
            sweep = True if ("读全" in text or "全部" in text or "滑" in text) else None
            on_stage("正在识别当前桌面窗口控件与多屏巡航读全文字")
            return self.exec_tool("desktop_inspect_ui", {"app_query": app_name, "force_ocr": force_ocr, "sweep_scroll": sweep})

        if any(k in text for k in ("有哪些窗口", "打开了什么", "窗口列表")):
            on_stage("正在检查当前桌面打开的窗口")
            return self.exec_tool("desktop_list_windows", {})

        # 4. 帮助与指令引导
        if any(k in text for k in ("怎么用", "帮助", "能做什么", "功能")):
            return {
                "ok": True,
                "summary": (
                    "我是声伴，您有什么事直接按住空格跟我说就行。"
                    "比如让我看看现在的网页讲什么、帮您核算报销表写进汇总，或者找微信里刚发的文件。"
                ),
            }

        return {
            "ok": True,
            "summary": (
                f"我听到您说“{text}”了。您可以直接问我当前页面有什么，或者让我帮您查表格、扫网页、找文件。"
            ),
        }

    def _handle_office(
        self,
        text: str,
        on_stage: Callable[[str], None],
        is_cancelled: Callable[[], bool],
    ) -> Dict[str, Any]:
        # 仅读取 Word 汇总
        if ("读" in text or "看" in text) and "汇总" in text and not any(k in text for k in ("算", "核对", "写", "追加")):
            on_stage("正在读取月度汇总文档")
            return self.exec_tool("office_read_word", {"file_query": "月度汇总"})

        # 1. 核算 Excel 表格
        category = "差旅费" if "差旅" in text else ""
        if not category:
            m_cat = re.search(r"([一-龥]{2,5}费)", text)
            if m_cat:
                category = m_cat.group(1)

        excel_query = "报销表"
        m_file = re.search(r"(\d+月份?[^\s，。里的]{1,8}表)", text)
        if m_file:
            excel_query = m_file.group(1)

        on_stage(f"正在检索并核算《{excel_query}》")
        excel_res = self.exec_tool(
            "office_analyze_excel",
            {"file_query": excel_query, "target_column": "金额", "category_filter": category},
        )
        if not excel_res.get("ok") or is_cancelled():
            return excel_res

        self._last_excel_result = excel_res
        time.sleep(0.25)

        # 2. 若用户同时要求写入 Word 汇总末尾 -> 触发双震硬拦截确认 + 快照 + 实证核验！
        if any(k in text for k in ("写进", "写入", "追加", "填进", "写到")):
            word_query = "月度汇总"
            m_doc = re.search(r"(?:写进|写入|追加至?|写到)《?([^\s，。末尾结尾]{2,12})》?", text)
            if m_doc:
                cand = m_doc.group(1).replace("文档", "").strip()
                if cand:
                    word_query = cand

            label = excel_res.get("label", "费用")
            total_str = excel_res.get("total_formatted", "0")
            matched_rows = excel_res.get("matched_rows", 0)
            line_to_write = (
                f"【声伴核验汇总】3月份{label}共 {matched_rows} 笔，合计 {total_str} 元"
                f"（来源：《{excel_res.get('filename', excel_query)}》）。"
            )
            confirm_desc = (
                f"核对{label}合计 {total_str} 元，即将追加至《{word_query}.docx》末尾，写入后可连按两次退出键撤回"
            )
            return self.exec_tool(
                "office_append_word",
                {
                    "file_query": word_query,
                    "content_to_append": line_to_write,
                    "confirm_description": confirm_desc,
                },
            )

        return excel_res

    @staticmethod
    def _guess_app_name(text: str) -> str:
        for name in (
            "苹果音乐", "Apple Music", "网易云音乐", "QQ音乐", "微信", "QQ",
            "记事本", "计算器", "设置", "照片", "浏览器", "谷歌浏览器",
            "表格", "文档", "音乐", "Word", "Excel", "Chrome", "Edge",
        ):
            if name.lower() in text.lower():
                return name
        return ""
