"""声伴 v6.0 四步强约束认知状态机 (`ConstrainedAgent`)：

所有调度 100% 通过 MCPHub 标准 MCP 协议执行，软件层强制约束大模型/执行链路：
1. SlotAndAmbiguityGate：缺参（如问 AI 没带问题、打开模糊歌单、中文姓名未拆字）物理拦停并开口追问；
2. SkillLoad & ToolMasking：动态挂载唯一匹配的 SKILL.md 规程，并按 Skill 白名单物理隔离 MCP 工具视野；
3. InspectBeforeAct & CircuitBreaker：经 MCPHub 强制“先查列表再动手”，同工具失败 2 次立即熔断；
4. OutcomeVerifier & BlindSpeech：核验真凭实据，全出口清洗黑话，按朋友自然口语汇报。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional

from pypinyin import lazy_pinyin

from app.brain.codearts_cli import CodeArtsCLIClient
from app.brain.skill_registry import SkillRegistry, SkillSpec
from app.config import AppConfig
from app.events import strip_emoji
from app.feedback.voice_io import humanize_for_blind_speech
from app.mcp_hub.hub import MCPHub, TurnGuardState

logger = logging.getLogger("shengban.brain.agent")

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

_RADICAL_CHAR_MAP = {
    ("山丘", "qiu"): "丘", ("山秋", "qiu"): "丘", ("丘陵", "qiu"): "丘",
    ("耳朵", "qiu"): "邱", ("双耳", "qiu"): "邱", ("耳旁", "qiu"): "邱",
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
    ("走之", "zhao"): "赵",
}


def _pinyin_of(ch: str) -> str:
    try:
        res = lazy_pinyin(ch, errors="default")
        return res[0].lower() if res else ch.lower()
    except Exception:
        return ch.lower()


def resolve_char_from_clue(target_char: str, clue_clause: str) -> str:
    clause = clue_clause.strip()
    t_py = _pinyin_of(target_char)
    for (kw, py), real_ch in _RADICAL_CHAR_MAP.items():
        if kw in clause and (py == t_py or real_ch == target_char):
            return real_ch
    before_de = clause.split("的")[0] if "的" in clause else clause
    for ch in before_de:
        if "\u4e00" <= ch <= "\u9fff" and _pinyin_of(ch) == t_py and ch != target_char:
            if not (ch == "秋" and t_py == "qiu"):
                return ch
    return target_char


def resolve_name_from_clarification(raw_name: str, clarification: str) -> str:
    clauses = [c.strip() for c in re.split(r"[，,。；;、\s]+", clarification.strip()) if c.strip()]
    out_chars = list(raw_name.strip())
    if not out_chars:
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

    used_idx = set()
    for cl in clauses:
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


class ConstrainedAgent:
    """声伴 v6.0 唯一调度入口：四步强约束状态机 + 100% MCPHub 调度 + Skill 白名单隔离。"""

    def __init__(
        self,
        cfg: AppConfig,
        mcp_hub: MCPHub,
        skills: SkillRegistry,
        cli_client: CodeArtsCLIClient,
        summarizer: Any = None,
    ) -> None:
        self.cfg = cfg
        self.hub = mcp_hub
        self.skills = skills
        self.cli = cli_client
        self.summarizer = summarizer

        self._pending_state: Optional[Dict[str, Any]] = None
        self._last_skill_name: Optional[str] = None
        self._last_summary: str = ""

    @property
    def pending_state(self) -> Optional[Dict[str, Any]]:
        return self._pending_state

    def clear_pending(self) -> None:
        self._pending_state = None

    @staticmethod
    def _is_explicit_topic_switch(text: str) -> bool:
        return bool(
            re.search(
                r"(?:关闭|关掉|打开\s*steam|steam|起点|报销表|几点|电量|网络|体检|撤回|隐私打码|对比.*文档|现在页面|屏幕上|界面上)",
                text,
                re.IGNORECASE,
            )
        )

    def _call_mcp(
        self,
        server: str,
        tool: str,
        args: Dict[str, Any],
        turn_state: TurnGuardState,
        skill: Optional[SkillSpec],
    ) -> Dict[str, Any]:
        allow = skill.mcp_servers if skill else None
        return self.hub.call_tool(
            server_name=server,
            tool_name=tool,
            arguments=args,
            turn_state=turn_state,
            allowed_servers=allow,
        )

    def _handle_pre_closes(self, text: str, turn_state: TurnGuardState, on_stage: Callable[[str], None]) -> bool:
        """若整句话带前置关闭某软件指令，先走 comm_mcp 关掉；若无后续任务直接返回 True。"""
        closed_any = False
        for pat, target in (
            (r"(?:关闭|关掉|退出)\s*(?:微\s*信|wechat)", "微信"),
            (r"(?:关闭|关掉|退出)\s*(?:苹\s*果\s*音\s*乐|音乐|apple\s*music)", "苹果音乐"),
            (r"(?:关闭|关掉|退出)\s*(?:网\s*页|浏\s*览\s*器|chrome)", "Chrome"),
            (r"(?:关闭|关掉|退出)\s*steam", "Steam"),
        ):
            if re.search(pat, text, re.IGNORECASE):
                on_stage(f"先把{target}关掉")
                self.hub.call_tool(
                    "shengban_comm_mcp",
                    "app_launch_or_close",
                    {"app_name": target, "action": "close"},
                    turn_state=turn_state,
                    allowed_servers=["shengban_comm_mcp"],
                )
                closed_any = True
        return closed_any and not bool(re.search(r"(?:打开|去|搜|放|播|问|看|查|建|写|念|算|比)", text))

    # ------------------------------------------------------------------
    # Stage 1：承接多轮追问槽位
    # ------------------------------------------------------------------
    def _continue_pending_slot(
        self,
        text: str,
        turn_state: TurnGuardState,
        on_stage: Callable[[str], None],
    ) -> Optional[Dict[str, Any]]:
        st = self._pending_state
        if st is None or self._is_explicit_topic_switch(text):
            return None

        st_type = st.get("type")

        if st_type == "ai_question":
            self._pending_state = None
            q = re.sub(r"^(?:我想问|请问|问一下|帮我问)[:：，,\s]*", "", text).strip("。！？!? ")
            if not q:
                return {"ok": True, "need_confirm": True, "summary": "你想具体问什么问题呀？直接说问题本身就行。"}
            skill = self.skills.get("web-novel-research-sop")
            on_stage("这就帮你联网查清楚答案")
            return self._call_mcp("shengban_web_mcp", "web_direct_search", {"query": q}, turn_state, skill)

        if st_type == "doc_confirm":
            if any(k in text for k in ("的", "旁", "头", "底", "山丘", "山秋", "宝盖", "金字", "三点水", "没错", "直接写", "写吧")):
                self._pending_state = None
                raw_name = st.get("name", "")
                real_name = raw_name if any(k in text for k in ("没错", "直接写", "就是这个")) else resolve_name_from_clarification(raw_name, text)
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
                skill = self.skills.get("office-file-sop")
                on_stage(f"字都对准啦，正写进《{title}》存起来")
                res = self._call_mcp(
                    "shengban_office_mcp",
                    "doc_write",
                    {
                        "mode": "create",
                        "title": title,
                        "sections_json": f'[{{"heading": "{title}", "content": {body!r}}}]' if False else "",
                        "content": body,
                        "filename": title,
                        "save_dir": "desktop",
                    },
                    turn_state,
                    skill,
                )
                if res.get("ok"):
                    return {
                        **res,
                        "summary": (
                            f"对清楚啦！已经把姓名{real_name}"
                            + (f"、学校{school}" if school else "")
                            + (f"、学号{sid}" if sid else "")
                            + f"，工工整整写进桌面上的《{res.get('filename', title + '.docx')}》存好了。"
                        ),
                    }
                return res

        if st_type == "playlist_pick":
            cands: List[str] = st.get("candidates") or []
            pos = str(st.get("position") or "")
            if any(k in text for k in ("最后一首", "最后1首", "最新")):
                pos = "last"
            elif any(k in text for k in ("第一首", "第1首")):
                pos = "first"

            chosen_pl = ""
            tl = text.lower()
            for cand in cands:
                if cand.lower() in tl:
                    chosen_pl = cand
                    break
            if not chosen_pl:
                idx = _extract_number(text, r"第?\s*([1-9一二三四五])\s*个?")
                if idx and 1 <= idx <= len(cands):
                    chosen_pl = cands[idx - 1]
            if not chosen_pl and "最后一" in text and cands:
                # 兜底尝试从用户提及的关键字中匹配歌单名
                for cand in cands:
                    if cand.lower().replace(" ", "") in tl.replace(" ", ""):
                        chosen_pl = cand
                        break
            if chosen_pl:
                self._pending_state = None
                skill = self.skills.get("music-playlist-sop")
                on_stage(f"这就帮你去「{chosen_pl}」歌单里挑好那首歌放起来")
                return self._call_mcp(
                    "shengban_media_mcp",
                    "music_play_target",
                    {"playlist_name": chosen_pl, "position": pos or "first"},
                    turn_state,
                    skill,
                )

        if st_type == "notification_sender":
            cands = st.get("candidates") or []
            app_f = st.get("app_filter", "")
            skill = self.skills.get("im-notification-sop")
            if any(k in text for k in ("是的", "对的", "就是他", "就是她", "第一个", "看吧")) and cands:
                self._pending_state = None
                return self._call_mcp(
                    "shengban_comm_mcp",
                    "notification_list_recent",
                    {"app_filter": app_f, "sender_filter": cands[0]},
                    turn_state,
                    skill,
                )
            idx = _extract_number(text, r"第\s*([1-9一二三四五])\s*个")
            if idx and 1 <= idx <= len(cands):
                self._pending_state = None
                return self._call_mcp(
                    "shengban_comm_mcp",
                    "notification_list_recent",
                    {"app_filter": app_f, "sender_filter": cands[idx - 1]},
                    turn_state,
                    skill,
                )
            resolved = resolve_name_from_clarification("", text) or text.strip("。！？!? ")
            if resolved:
                self._pending_state = None
                return self._call_mcp(
                    "shengban_comm_mcp",
                    "notification_list_recent",
                    {"app_filter": app_f, "sender_filter": resolved},
                    turn_state,
                    skill,
                )

        if st_type == "send_message_slot":
            missing = st.get("missing")
            rec = st.get("recipient", "")
            msg = st.get("message_text", "")
            ch = st.get("channel", "feishu")
            if missing == "recipient":
                rec = text.strip("。！？!? ")
            elif missing == "message_text":
                msg = text.strip("。！？!? ")
            if rec and msg:
                self._pending_state = None
                skill = self.skills.get("im-notification-sop")
                return self._call_mcp(
                    "shengban_comm_mcp",
                    "comm_send_message",
                    {"channel": ch, "recipient": rec, "message_text": msg},
                    turn_state,
                    skill,
                )

        if st_type == "notification_detail":
            self._pending_state = None
            if any(k in text for k in ("好", "行", "念", "读", "细看", "细说", "可以", "嗯", "是", "说说", "听听", "来吧")) and len(text) <= 14:
                items = st.get("items") or []
                lines = [
                    f"第{i}条，{it.get('time_label', '')} {it.get('sender', '对方')}说：{it.get('content', '')}"
                    for i, it in enumerate(items[:5], 1)
                ]
                return {"ok": True, "summary": "行，我一条一条念给你听啊。" + "；".join(lines) + "。"}
            return None

        if st_type == "novel_book":
            book = text.strip("《》。！？!? ")
            if book:
                self._pending_state = None
                skill = self.skills.get("web-novel-research-sop")
                return self._call_mcp(
                    "shengban_web_mcp",
                    "novel_search_and_read",
                    {"book_name": book, "chapter_query": "第一章"},
                    turn_state,
                    skill,
                )

        return None

    # ------------------------------------------------------------------
    # Stage 2 & 3：锁定 Skill -> 受限 MCP 执行闭环
    # ------------------------------------------------------------------
    def _run_skill_mcp_sop(
        self,
        text: str,
        skill: SkillSpec,
        turn_state: TurnGuardState,
        on_stage: Callable[[str], None],
        is_cancelled: Callable[[], bool],
        on_step_speech: Optional[Callable[[str], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        low = text.lower()
        step_cb = on_step_speech or (lambda _s: None)

        # ---------- 1. office-file-sop ----------
        if skill.name == "office-file-sop":
            # 文档对比
            if any(k in text for k in ("对比", "不同", "差异", "找不同")) and any(k in text for k in ("合同", "文档", "版本", "版")):
                on_stage("正在对比两份文档的差异条款")
                found = self._call_mcp("shengban_office_mcp", "file_search", {"keyword": "合同"}, turn_state, skill)
                files = [f["name"] for f in (found.get("files") or []) if f.get("name", "").endswith((".docx", ".pdf", ".txt"))]
                if len(files) >= 2:
                    return self._call_mcp("shengban_office_mcp", "doc_diff", {"file_a": files[1], "file_b": files[0]}, turn_state, skill)
                return self._call_mcp("shengban_office_mcp", "doc_diff", {"file_a": "第一版", "file_b": "第二版"}, turn_state, skill)

            # 口述人名新建 Word 文档（含同音字偏旁硬追问门控）
            if any(k in low for k in ("word", "文档")) and any(k in text for k in ("建", "创建", "生成", "新建", "写")):
                m_name = re.search(r"(?:名字|姓名)(?:是|叫)\s*([\u4e00-\u9fff]{2,4})", text)
                m_school = re.search(r"(?:大学|学校|就读|在)\s*(?:是|为|叫)?\s*([\u4e00-\u9fff]{3,16}(?:大学|学院|中学|学校))", text)
                m_sid = re.search(r"(?:学号)\s*(?:是|为)?\s*([A-Za-z]?\s*\d{4,14})", text)
                if m_name or m_school or m_sid:
                    raw_name = m_name.group(1).strip() if m_name else ""
                    school = m_school.group(1).strip() if m_school else ""
                    sid = re.sub(r"\s+", "", m_sid.group(1)) if m_sid else ""
                    title = "个人信息" if "个人信息" in text or (raw_name and sid) else (raw_name or "个人文档")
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
                                f"好呀，{known_str}就是怕同音字把名字写错，"
                                f"写进文档前我想先跟你对一下：{raw_name}这几个字分别是{ch_hints}呀？比如按偏旁或者组个词跟我说一声就行。"
                            ),
                        }
                    lines = []
                    if raw_name:
                        lines.append(f"姓名：{raw_name}")
                    if school:
                        lines.append(f"大学：{school}")
                    if sid:
                        lines.append(f"学号：{sid}")
                    body = "\n".join(lines) or text
                    return self._call_mcp(
                        "shengban_office_mcp",
                        "doc_write",
                        {"mode": "create", "title": title, "content": body, "filename": title, "save_dir": "desktop"},
                        turn_state,
                        skill,
                    )

            # 算报销表并写汇总 Word
            if any(k in text for k in ("报销", "差旅", "总额", "总共", "合计", "算一下", "表格")):
                file_q = "报销表"
                if "3月" in text or "三月" in text:
                    file_q = "3月份报销表"
                cat = "差旅费" if "差旅" in text else ""
                step_cb(f"找到表格啦，正在帮你算{cat or '金额'}的总数。")
                self._call_mcp("shengban_office_mcp", "excel_inspect", {"file_query": file_q}, turn_state, skill)
                calc = self._call_mcp(
                    "shengban_office_mcp",
                    "excel_calculate",
                    {"file_query": file_q, "target_column": "金额", "category_filter": cat},
                    turn_state,
                    skill,
                )
                if not calc.get("ok"):
                    return calc
                if any(w in text for w in ("写入", "写到", "记到", "汇入", "写进", "汇总", "月度汇总")):
                    if is_cancelled():
                        return {"ok": False, "cancelled": True, "error": "好，我停下来了。"}
                    step_cb("账算好啦，这就帮你添进月度汇总里。")
                    total_fmt = calc.get("total_formatted", "")
                    label = calc.get("label", "费用")
                    snippet = f"{file_q}中{label}共 {calc.get('matched_rows', 0)} 条，合计 {total_fmt} 元。"
                    app_res = self._call_mcp(
                        "shengban_office_mcp",
                        "doc_write",
                        {"mode": "append", "file_query": "月度汇总", "content": snippet},
                        turn_state,
                        skill,
                    )
                    if not app_res.get("ok"):
                        return app_res
                    return {
                        "ok": True,
                        "excel": calc,
                        "word": app_res,
                        "verified_evidence": {"excel_total": total_fmt, "word_file": app_res.get("filename", "")},
                        "summary": (
                            f"算清楚啦，{file_q}里的{label}一共 {calc.get('matched_rows', 0)} 笔，加起来总共 {total_fmt} 元，"
                            f"而且已经帮你稳稳当当添进《{app_res.get('filename', '月度汇总.docx')}》末尾存好啦。"
                        ),
                    }
                return calc

            # 录音转文字
            if any(k in text for k in ("录音转", "音频转", "转写录音", "听一下录音")):
                m_aud = re.search(r"《([^》]+)》", text)
                q_file = m_aud.group(1) if m_aud else text
                on_stage("正在把这段录音转成文字")
                return self._call_mcp("shengban_office_mcp", "audio_file_transcribe", {"file_query": q_file}, turn_state, skill)

            # 模糊搜文件（报名表 / 附件 / 最近文件）
            if any(k in text for k in ("找", "搜", "文件", "报名表", "附件", "下载")):
                kw = ""
                for candidate in ("报名表", "报销表", "汇总", "合同", "方案", "个人信息"):
                    if candidate in text:
                        kw = candidate
                        break
                step_cb(f"正去桌面和常用文件夹里帮你找{kw or '文件'}呢。")
                res = self._call_mcp(
                    "shengban_office_mcp",
                    "file_search",
                    {"keyword": kw, "recent_hours": 48.0 if not kw else 0.0, "search_content": bool(kw)},
                    turn_state,
                    skill,
                )
                if kw == "报名表" and res.get("files"):
                    top_name = res["files"][0]["name"]
                    if top_name.endswith((".xlsx", ".xlsm")):
                        insp = self._call_mcp("shengban_office_mcp", "excel_inspect", {"file_query": res["files"][0]["path"]}, turn_state, skill)
                        if insp.get("ok"):
                            return insp
                return res

            # 读 Word/PDF
            if any(k in text for k in ("读", "念", "看", "打开")) and any(k in low for k in ("word", "pdf", "文档", "合同", "方案")):
                kw = ""
                for cand in ("月度汇总", "个人信息", "总体方案", "合同"):
                    if cand in text:
                        kw = cand
                        break
                sec_num = _extract_number(text, r"第\s*([0-9一二三四五六七八九十]+)\s*(?:部分|节|章)")
                return self._call_mcp(
                    "shengban_office_mcp",
                    "doc_read",
                    {"file_query": kw, "section_index": sec_num},
                    turn_state,
                    skill,
                )

        # ---------- 2. music-playlist-sop ----------
        if skill.name == "music-playlist-sop":
            # 纯播放控制（暂停/切歌/查当前/调音量）
            if any(k in text for k in ("下一首", "切歌")):
                return self._call_mcp("shengban_media_mcp", "media_transport_control", {"action": "next"}, turn_state, skill)
            if any(k in text for k in ("上一首", "前一首")):
                return self._call_mcp("shengban_media_mcp", "media_transport_control", {"action": "prev"}, turn_state, skill)
            if any(k in text for k in ("暂停", "停掉", "别放了", "把歌停")):
                return self._call_mcp("shengban_media_mcp", "media_transport_control", {"action": "pause"}, turn_state, skill)
            if any(k in text for k in ("正在放", "放的什么", "当前曲目", "这首歌叫什么")):
                return self._call_mcp("shengban_media_mcp", "media_transport_control", {"action": "status"}, turn_state, skill)

            pos = ""
            if any(k in text for k in ("最后一首", "最后1首", "最新添加", "最底")):
                pos = "last"
            elif any(k in text for k in ("第一首", "第1首")):
                pos = "first"

            # 提取明确歌单名
            pl_name = ""
            m_eng = re.search(r"\b(systemo|system\s*small)\b", low)
            if m_eng:
                pl_name = "systemo"
            elif any(k in text for k in ("喜爱歌曲", "我喜欢的", "我最喜欢的")):
                pl_name = "喜爱歌曲"
            elif "本地音乐" in text:
                pl_name = "本地音乐文件夹"
            else:
                m_pl = re.search(r"(?:播放|放|打开|看|查)\s*([A-Za-z0-9\u4e00-\u9fff _-]{2,20}?)\s*(?:的?歌单|列表)", text)
                if m_pl:
                    cand = m_pl.group(1).strip("我的个 ")
                    if cand and cand not in ("苹果音乐", "音乐"):
                        pl_name = cand

            m_song = re.search(r"《([^》]+)》", text)
            song_q = m_song.group(1).strip() if m_song else ""

            # 只要提到苹果音乐或明确点歌单/最后一首，走真实苹果音乐控制，绝不用假歌单敷衍！
            if any(k in low for k in ("苹果音乐", "apple music")) or pl_name or song_q:
                if not pl_name and not song_q and not pos:
                    on_stage("正在帮你把苹果音乐打开")
                    return self._call_mcp("shengban_desktop_mcp", "desktop_launch_app", {"app_query": "苹果音乐", "clear_screen": False}, turn_state, skill)
                on_stage(f"正在打开苹果音乐帮你找“{pl_name or song_q}”")
                return self._call_mcp(
                    "shengban_desktop_mcp",
                    "music_play_control",
                    {"goal": text, "playlist_query": pl_name, "song_query": song_q, "position": pos},
                    turn_state,
                    skill,
                )

            if any(k in text for k in ("有哪些歌单", "有什么歌单", "查歌单")):
                res = self._call_mcp("shengban_media_mcp", "music_list_playlists", {}, turn_state, skill)
                if res.get("ok") and res.get("playlists"):
                    self._pending_state = {
                        "type": "playlist_pick",
                        "candidates": [p["name"] for p in (res.get("playlists") or [])],
                        "position": pos,
                    }
                return res

            # 若只说“打开我的歌单/放歌单”，先查真实歌单并温柔追问具体名字，绝不瞎猜
            res = self._call_mcp("shengban_media_mcp", "music_list_playlists", {}, turn_state, skill)
            cands = [p["name"] for p in (res.get("playlists") or [])] if res.get("ok") else []
            if cands:
                self._pending_state = {"type": "playlist_pick", "candidates": cands, "position": pos}
                return {
                    "ok": True,
                    "need_confirm": True,
                    "candidates": cands,
                    "verified_evidence": res.get("verified_evidence"),
                    "summary": res["summary"],
                }
            return {
                "ok": True,
                "need_confirm": True,
                "summary": "你想听哪个歌单呀？直接告诉我歌单名字，我就打开苹果音乐帮你放。",
            }

        # ---------- 3. game-app-sop ----------
        if skill.name == "game-app-sop":
            if any(k in text for k in ("全部清掉", "清屏", "回到桌面", "返回桌面", "收起窗口")):
                self._call_mcp("shengban_desktop_mcp", "desktop_clear_screen", {}, turn_state, skill)
                if not any(k in text for k in ("打开", "启动", "玩", "看看", "查")):
                    return {"ok": True, "summary": "好嘞，已经把桌面上挡路的窗口全部收干净啦。"}
            if "steam" in low or "游戏" in text:
                if any(k in text for k in ("哪些", "什么", "库", "都有", "列表", "看看", "查")):
                    on_stage("正帮你翻一下游戏库清单")
                    return self._call_mcp("shengban_media_mcp", "steam_list_installed_games", {}, turn_state, skill)
                m_game = re.search(r"(?:打开|启动|玩)\s*(?:steam\s*(?:里|的)?)?《?([A-Za-z0-9\u4e00-\u9fff :_-]{2,28})》?", text, re.I)
                if m_game:
                    gname = m_game.group(1).strip()
                    if gname.lower() != "steam":
                        return self._call_mcp("shengban_media_mcp", "steam_launch_game", {"appid_or_name": gname}, turn_state, skill)
                    return self._call_mcp("shengban_media_mcp", "steam_list_installed_games", {}, turn_state, skill)
            if any(k in text for k in ("哪些窗口", "开着什么", "装了哪些软件")):
                return self._call_mcp("shengban_comm_mcp", "app_list_installed_or_running", {"scope": "all"}, turn_state, skill)

        # ---------- 4. web-novel-research-sop ----------
        if skill.name == "web-novel-research-sop":
            if "起点" in text or ("小说" in text and any(k in text for k in ("搜", "找", "读", "念", "第一章", "试读"))):
                book = "冬日重现" if "冬日重现" in text else ""
                if not book:
                    m_b = re.search(r"(?:搜|搜索|找|看|打开|读|听)\s*《?([\u4e00-\u9fffA-Za-z0-9]{2,18})》?(?:的?第|，|,|\s|$)", text)
                    if m_b:
                        cand = m_b.group(1)
                        for bad in ("起点小说", "起点中文网", "起点", "小说"):
                            cand = cand.replace(bad, "")
                        book = cand.strip()
                if not book or book in ("本", "一本", "这本"):
                    self._pending_state = {"type": "novel_book"}
                    return {"ok": True, "need_confirm": True, "summary": "你想在起点听哪本小说呀？跟我说个书名我马上帮你找来念。"}
                on_stage(f"正在去起点帮你找《{book}》")
                step_cb(f"这就去起点帮你翻《{book}》的开头啊。")
                return self._call_mcp(
                    "shengban_web_mcp",
                    "novel_search_and_read",
                    {"book_name": book, "chapter_query": "第一章"},
                    turn_state,
                    skill,
                )

            has_explicit_url = bool(re.search(r"(?:https?://|www\.|\.com|\.cn)", text, re.I))
            if not has_explicit_url and re.search(
                r"(?:桌面|页面|网页|界面|屏幕|当前页|这页|窗口|上面).*(?:有什么|有啥|写着|写的|内容|讲什么|是什么)"
                r"|(?:看看|读一下|念一下|扫一下)(?:当前|现在|这个)?(?:桌面|页面|网页|界面|屏幕|窗口)",
                text,
            ):
                hint = ""
                if "桌面" in text and "不是桌面" not in text:
                    hint = "桌面"
                elif ("浏览器" in text or "网页" in text) and "不是浏览器" not in text and "不是网页" not in text:
                    hint = "浏览器"
                on_stage("正在帮你把眼前的页面看全")
                return self._call_mcp(
                    "shengban_desktop_mcp",
                    "screen_inspect_current",
                    {"target_hint": hint, "sweep_scroll": True},
                    turn_state,
                    skill,
                )

            if any(k in low for k in ("gemini", "问", "提问", "搜索", "查一下", "怎么")):
                stripped_q = re.sub(
                    r"^(?:帮我|请|麻烦)?(?:去|用|打开|让|跟|给|向)?\s*(?:gemini|ai|大模型|浏览器)?\s*(?:去|帮我)?\s*(?:提?问一下|问一问|问|提问|查一下|搜一下|搜索)?\s*(?:gemini)?\s*",
                    "",
                    text,
                    flags=re.I,
                ).strip("。！？!? ")
                is_empty_ask = (
                    not stripped_q
                    or bool(re.match(r"^(?:一?个|一?点|一?件|几个)?(?:问题|事儿?)$", stripped_q))
                    or bool(re.search(r"(?:问|提).*?(?:一?个|点)?问题\s*[。！？!?]*$", text))
                )
                if is_empty_ask:
                    self._pending_state = {"type": "ai_question"}
                    return {
                        "ok": True,
                        "need_confirm": True,
                        "summary": "你想问什么问题呀？直接跟我说问题内容就行，我马上帮你查清楚念给你听。",
                    }
                q = stripped_q or text
                if q:
                    on_stage("正在帮你查清楚答案")
                    return self._call_mcp("shengban_web_mcp", "web_direct_search", {"query": q}, turn_state, skill)

            if any(k in text for k in ("购物演示", "测试网页", "演示网页")):
                return self._call_mcp("shengban_web_mcp", "browser_open_demo_shop", {}, turn_state, skill)
            if any(k in text for k in ("标签页", "比价")):
                act = "compare" if "比价" in text else ("close" if "关" in text else "list")
                return self._call_mcp("shengban_web_mcp", "browser_tabs_manage", {"action": act}, turn_state, skill)

        # ---------- 5. im-notification-sop ----------
        if skill.name == "im-notification-sop":
            if any(k in text for k in ("发消息", "发信息", "发一条", "发飞书", "发钉钉", "发微信")):
                m_send = re.search(
                    r"(?:给|向)\s*([^\s，。,:：]{1,14}?)\s*(?:发(?:飞书|钉钉|微信|qq)?(?:消息|信息)?|说)(?:说)?[：:，,\s]*(.*)$",
                    text,
                    re.I,
                )
                rec = m_send.group(1).strip() if m_send else ""
                msg = re.sub(r"^(?:消息|信息)?(?:说|内容是)[：:，,\s]*", "", (m_send.group(2) if m_send else "")).strip()
                ch = "dingtalk" if "钉钉" in text else ("wechat" if "微信" in text else "feishu")
                if not rec:
                    self._pending_state = {"type": "send_message_slot", "missing": "recipient", "channel": ch, "message_text": msg}
                    return {"ok": True, "need_confirm": True, "summary": "你想把消息发给谁呀？"}
                if not msg:
                    self._pending_state = {"type": "send_message_slot", "missing": "message_text", "channel": ch, "recipient": rec}
                    return {"ok": True, "need_confirm": True, "summary": f"给“{rec}”发什么内容呀？告诉我我先确认好再发。"}
                return self._call_mcp(
                    "shengban_comm_mcp",
                    "comm_send_message",
                    {"channel": ch, "recipient": rec, "message_text": msg},
                    turn_state,
                    skill,
                )

            app_f = "微信" if "微信" in text else ("飞书" if "飞书" in text else ("QQ" if "qq" in low else ""))
            m_sender = re.search(
                r"(?:我和|和|跟)\s*([^\s，。！？的]{1,14}?)\s*(?:的?(?:微\s*信|qq|飞书|钉钉)?\s*(?:聊天|对话|消息)(?:记录|内容)?|聊了什么)|([^\s，。！？的]{1,14}?)\s*发(?:了|来)什么消息",
                text,
                re.I,
            )
            sender = (m_sender.group(1) or m_sender.group(2) or "").strip("的 ") if m_sender else ""
            if any(k in text for k in ("全部清掉", "清屏")):
                self._call_mcp("shengban_desktop_mcp", "desktop_clear_screen", {}, turn_state, skill)
            if "微信" in text and "通知" not in text:
                if sender:
                    on_stage(f"正在打开微信找你和{sender}的聊天记录")
                    return self._call_mcp("shengban_desktop_mcp", "wechat_read_messages", {"contact_query": sender}, turn_state, skill)
                if any(k in text for k in ("打开", "启动", "切到", "拉起")):
                    on_stage("正在帮你把微信打开")
                    return self._call_mcp("shengban_desktop_mcp", "desktop_launch_app", {"app_query": "微信", "clear_screen": True}, turn_state, skill)
            on_stage("正在帮你翻一下最近的系统通知")
            res = self._call_mcp(
                "shengban_comm_mcp",
                "notification_list_recent",
                {"app_filter": app_f, "sender_filter": sender, "limit": 10},
                turn_state,
                skill,
            )
            if res.get("need_confirm_name"):
                self._pending_state = {
                    "type": "notification_sender",
                    "app_filter": app_f,
                    "candidates": res.get("ambiguous_candidates") or [],
                }
            elif res.get("can_read_detail") and res.get("notifications"):
                self._pending_state = {
                    "type": "notification_detail",
                    "items": res["notifications"],
                }
            return res

        # ---------- 6. system-companion-sop ----------
        if skill.name == "system-companion-sop":
            if any(k in text for k in ("几点", "几号", "星期几")):
                return self._call_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "time"}, turn_state, skill)
            if any(k in text for k in ("电量", "多少电", "充电")):
                return self._call_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "battery"}, turn_state, skill)
            if any(k in text for k in ("网", "wifi")):
                return self._call_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "network"}, turn_state, skill)
            if any(k in text for k in ("卡死", "未响应")):
                return self._call_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "kill_hung"}, turn_state, skill)
            if "锁屏" in text:
                return self._call_mcp("shengban_comm_mcp", "system_health_and_status", {"check_type": "lock"}, turn_state, skill)
            if any(k in text for k in ("剪贴板", "复制")):
                return self._call_mcp("shengban_comm_mcp", "clipboard_and_reminder", {"domain": "clipboard", "action": "list"}, turn_state, skill)
            if any(k in text for k in ("提醒", "备忘", "待办")):
                act = "add" if any(k in text for k in ("提醒我", "记一下", "定个", "备忘")) else "list"
                return self._call_mcp(
                    "shengban_comm_mcp",
                    "clipboard_and_reminder",
                    {"domain": "reminder", "action": act, "content": text, "time_expr": text},
                    turn_state,
                    skill,
                )
            if any(k in text for k in ("隐私", "打码", "求助截图")):
                return self._call_mcp("shengban_comm_mcp", "safety_undo_or_privacy_capture", {"action": "privacy_capture"}, turn_state, skill)
            if any(k in text for k in ("换声音", "换音色", "换成华", "换男声", "换女声", "声音复刻", "什么语音", "什么声音")):
                act = "vcs_list" if "复刻" in text else ("status" if any(k in text for k in ("什么语音", "什么声音")) else "switch")
                return self._call_mcp("shengban_comm_mcp", "voice_manage", {"action": act, "target": text}, turn_state, skill)
            if any(k in text for k in ("撤回", "撤销", "恢复")):
                return self._call_mcp("shengban_comm_mcp", "safety_undo_or_privacy_capture", {"action": "undo"}, turn_state, skill)

        # ---------- 7. desktop-screen-sop（当前屏幕/桌面智能判别与视觉兜底） ----------
        if skill.name == "desktop-screen-sop":
            if any(k in text for k in ("接着念", "继续念", "继续往下念", "往下念", "念后面的", "念剩下的")):
                return self._call_mcp("shengban_desktop_mcp", "screen_continue_reading", {}, turn_state, skill)
            if any(k in text for k in ("返回桌面", "回到桌面", "清屏")):
                return self._call_mcp("shengban_comm_mcp", "app_launch_or_close", {"action": "clear_screen"}, turn_state, skill)
            if any(k in text for k in ("往下翻", "向下滚", "往下滑")):
                return self._call_mcp("shengban_desktop_mcp", "desktop_scroll", {"direction": "down", "region": "main", "amount": 2}, turn_state, skill)
            if any(k in text for k in ("往上翻", "向上滚", "往上滑")):
                return self._call_mcp("shengban_desktop_mcp", "desktop_scroll", {"direction": "up", "region": "main", "amount": 2}, turn_state, skill)
            if "微信附件" in text:
                return self._call_mcp("shengban_desktop_mcp", "desktop_find_wechat_file", {"keyword": "报名表", "copy_to_desktop": True}, turn_state, skill)

            hint = ""
            if "桌面图标" in text or "桌面文件" in text:
                hint = "桌面图标"
            elif "桌面" in text and "不是桌面" not in text:
                hint = "桌面"
            elif ("浏览器" in text or "网页" in text) and "不是浏览器" not in text and "不是网页" not in text:
                hint = "浏览器"
            elif any(k in text for k in ("文件窗口", "文件夹", "文件管理")):
                hint = "文件"
            on_stage("正在帮你把屏幕上的窗口和内容看全")
            return self._call_mcp(
                "shengban_desktop_mcp",
                "screen_inspect_current",
                {"target_hint": hint, "sweep_scroll": True},
                turn_state,
                skill,
            )

        return None

    # ------------------------------------------------------------------
    # Stage 4：真正大模型语义理解总结 + 朋友式普通人大白话收口
    # ------------------------------------------------------------------
    def _finalize_output(
        self,
        raw_res: Dict[str, Any],
        is_correction: bool = False,
        user_question: str = "",
        on_step_speech: Optional[Callable[[str], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        out = dict(raw_res or {"ok": False, "error": "没能拿到结果，要不换种说法我再帮你试一次？"})
        if out.get("ok"):
            # 若传感器返回了全景现场数据包，请回热常驻大模型真正理解并组织成普通盲人一听就懂的大白话！
            if (
                out.get("needs_llm_summary")
                and isinstance(out.get("llm_context"), dict)
                and self.summarizer is not None
                and self.summarizer.is_available
                and not (is_cancelled and is_cancelled())
            ):
                if on_step_speech is not None:
                    on_step_speech("画面都看清楚啦，正在帮你理一下重点，马上念给你听。")
                llm_text = self.summarizer.summarize_for_blind(
                    user_question=user_question or "现在页面上有什么",
                    context_data=out["llm_context"],
                    is_cancelled=is_cancelled,
                    timeout_sec=16.0,
                )
                if llm_text:
                    out["summary"] = llm_text
                    out["reply"] = llm_text
                    out["summarized_by_llm"] = True

            txt = str(out.get("summary") or out.get("reply") or "已经帮你办好啦。")
            if is_correction and not any(k in txt for k in ("抱歉", "怪我", "对不起")):
                txt = f"哎呀刚才怪我弄偏了，{txt}"
            clean = humanize_for_blind_speech(strip_emoji(txt))
            out["summary"] = clean
            out["reply"] = clean
            self._last_summary = clean
        else:
            err = str(out.get("error") or out.get("summary") or "刚才这一步没能顺利办成，要不换个说法我再帮你试一次。")
            clean_err = humanize_for_blind_speech(strip_emoji(err))
            out["error"] = clean_err
            out["summary"] = clean_err
        return out

    def _check_instant_slot_gate(self, intent_ut: str) -> Optional[Dict[str, Any]]:
        """零延迟缺参安全门控：仅拦截明显缺参数的 2 类指令（空问AI、未拆字口述中文人名建Word），绝不抢正常多步指令！"""
        low = intent_ut.lower()
        # 1. “帮我问 Gemini 一个问题 / 打开浏览器跟 Gemini 问一个问题” 但根本没说要问什么
        if any(k in low for k in ("gemini", "问", "提问")) and not any(
            k in intent_ut for k in ("微信", "音乐", "歌单", "页面", "桌面", "屏幕", "文件", "表格", "steam")
        ):
            stripped_q = re.sub(
                r"^(?:不用了|算了)?[，,\s]*(?:帮我|请|麻烦|让我)?(?:去|用|打开|让|跟|给|向)?\s*(?:浏览器|谷歌浏览器)?\s*(?:去|帮我|跟|向)?\s*(?:gemini|ai|大模型|浏览器)?\s*(?:去|帮我)?\s*(?:提?问一下|问一问|问|提问)?\s*(?:gemini)?\s*",
                "",
                intent_ut,
                flags=re.I,
            ).strip("。！？!? ")
            is_empty_ask = (
                (not stripped_q and "gemini" in low)
                or bool(re.match(r"^(?:一?个|一?点|一?件|几个)?(?:问题|事儿?)$", stripped_q))
                or bool(re.search(r"(?:问|提).*?(?:一?个|点)?问题\s*[。！？!?]*$", intent_ut))
            )
            if is_empty_ask:
                self._pending_state = {"type": "ai_question"}
                return {
                    "ok": True,
                    "need_confirm": True,
                    "summary": "你想问什么问题呀？直接跟我说问题内容就行，我马上帮你查清楚念给你听。",
                }

        # 2. 口述中文人名新建 Word 文档但没拆偏旁（防止同音字写错姓名）
        if any(k in low for k in ("word", "文档")) and any(k in intent_ut for k in ("建", "创建", "生成", "新建", "写")):
            m_name = re.search(r"(?:名字|姓名)(?:是|叫)\s*([\u4e00-\u9fff]{2,4})", intent_ut)
            m_school = re.search(r"(?:大学|学校|就读|在)\s*(?:是|为|叫)?\s*([\u4e00-\u9fff]{3,16}(?:大学|学院|中学|学校))", intent_ut)
            m_sid = re.search(r"(?:学号)\s*(?:是|为)?\s*([A-Za-z]?\s*\d{4,14})", intent_ut)
            if m_name:
                raw_name = m_name.group(1).strip()
                school = m_school.group(1).strip() if m_school else ""
                sid = re.sub(r"\s+", "", m_sid.group(1)) if m_sid else ""
                title = "个人信息" if "个人信息" in intent_ut or (raw_name and sid) else raw_name
                tail_text = intent_ut[intent_ut.find(raw_name) + len(raw_name):]
                already_explained = bool(
                    re.search(
                        r"(?:耳刀|耳朵|双耳|单人|双人|三点水|宝盖|金字|木字|草头|草字|言字|绞丝|山丘|山秋|哪个[\u4e00-\u9fff]|[\u4e00-\u9fff]是[\u4e00-\u9fff]{2,5}的[\u4e00-\u9fff])",
                        tail_text,
                    )
                )
                if not already_explained:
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
                            f"好呀，{known_str}就是怕同音字把名字写错，"
                            f"写进文档前我想先跟你对一下：{raw_name}这几个字分别是{ch_hints}呀？比如按偏旁或者组个词跟我说一声就行。"
                        ),
                    }
        return None

    # ------------------------------------------------------------------
    # 唯一对外主入口（声伴 v7.0 AI-First：在线由热常驻真 AI 统揽全盘，离线平滑切本地 SOP）
    # ------------------------------------------------------------------
    def execute(
        self,
        user_text: str,
        raw_clean: str = "",
        on_stage: Optional[Callable[[str], None]] = None,
        on_stream_log: Optional[Callable[[str], None]] = None,
        on_step_speech: Optional[Callable[[str], None]] = None,
        is_cancelled: Optional[Callable[[], bool]] = None,
        force_offline_sop: bool = False,
    ) -> Dict[str, Any]:
        stage_cb = on_stage or (lambda _s: None)
        step_speech_cb = on_step_speech or (lambda _s: None)
        cancel_cb = is_cancelled or (lambda: False)
        clean_ut = strip_emoji(raw_clean or user_text).strip()
        intent_ut = (
            re.sub(
                r"^(?:我说|我是说|刚才我说|我刚才说|我问你|我想问你|我说的是)[，,：:\s]*",
                "",
                clean_ut,
            ).strip()
            or clean_ut
        )
        is_correction = user_text.startswith("【用户纠错提醒】") or any(
            k in clean_ut for k in ("不对", "错了", "点错了", "看错了", "不是这个", "不是浏览器", "不是网页", "我说的是", "都没有打开")
        )

        # 确保 MCPHub 已就绪
        self.hub.start()
        turn_state = TurnGuardState(max_failures_per_tool=2)

        # Stage 1: 承接上一轮缺参追问槽位（例如刚追问了拆字偏旁、具体问题或歌单选择）
        pending_res = self._continue_pending_slot(intent_ut, turn_state, stage_cb)
        if pending_res is not None:
            return self._finalize_output(pending_res, is_correction=is_correction)

        # Stage 1.5: 零延迟缺参安全门控（只拦空问AI与未拆字人名建Word，绝不拦截任何正常指令）
        slot_gate_res = self._check_instant_slot_gate(intent_ut)
        if slot_gate_res is not None:
            return self._finalize_output(slot_gate_res, is_correction=is_correction)

        # 收集命中的领域 Skill 作为行动参考（绝不裁剪或锁死 AI 的 5 组 MCP 全视野！）
        skill = self.skills.match_skill(
            intent_ut,
            last_skill=None if is_correction else self._last_skill_name,
        )
        if skill is None and re.search(r"(?:现在|当前|眼前|面前).*(?:有什么|有啥|什么情况|开了啥|开着啥)|^(?:看看|看一眼|读一下)$", intent_ut):
            skill = self.skills.get("desktop-screen-sop")
        if is_correction and any(k in clean_ut for k in ("桌面", "桌面上", "屏幕", "当前窗口", "当前页面", "页面", "项面")):
            desk_sk = self.skills.get("desktop-screen-sop")
            if desk_sk is not None:
                skill = desk_sk
        if skill is not None:
            self._last_skill_name = skill.name

        # Stage 2 (主力通道 · AI-First)：100% 交权给热常驻华为云真 AI (DeepSeek-V4.1-Flash + 全量 5 组 MCP)！
        use_real_ai = (
            not force_offline_sop
            and str(self.cfg.get("brain.mode", "codearts_cli")) == "codearts_cli"
            and self.cli.is_ready
            and not self.cli._skip_until_restart
        )
        if use_real_ai:
            stage_cb("正在听懂你的意思，马上动手办")
            cli_prompt = user_text
            if skill is not None and not is_correction:
                # 仅附带简短行动要点提示，同时保留全部 5 组 MCP 自由组合能力以支持跨领域多步指令！
                cli_prompt = (
                    f"【参考规程提示：{skill.name}（若用户同时交办了清屏、开软件、看聊天、放歌等多步任务，可自由组合任意工具按顺序全部办完）】\n"
                    f"{skill.instructions}\n\n"
                    f"用户原话：{user_text}"
                )
            cli_res = self.cli.run_stream(
                user_text=cli_prompt,
                on_stage=stage_cb,
                on_stream_log=on_stream_log,
                on_step_speech=step_speech_cb,
            )
            if cli_res.get("ok") or cli_res.get("cancelled") or cli_res.get("timeout") or cancel_cb():
                return self._finalize_output(cli_res, is_correction=is_correction)
            logger.warning("云端热大脑本次未能完成，自动切换本地离线 SOP 兜底: %s", cli_res.get("error", ""))

        if cancel_cb():
            return self._finalize_output({"ok": False, "cancelled": True, "error": "任务已被用户中途打断。"})

        # Stage 3 (离线 / 故障兜底通道)：仅在无 AK/SK 或云端异常时才走本地 Python SOP
        if self._handle_pre_closes(intent_ut, turn_state, stage_cb):
            return self._finalize_output({"ok": True, "summary": "好嘞，已经帮你把那个窗口关掉啦。"})

        if skill is not None:
            turn_state.allowed_servers = set(skill.mcp_servers)
            stage_cb("正在用本地通道帮你办")
            sop_res = self._run_skill_mcp_sop(
                intent_ut,
                skill,
                turn_state,
                stage_cb,
                cancel_cb,
                on_step_speech=step_speech_cb,
            )
            if sop_res is not None:
                return self._finalize_output(
                    sop_res,
                    is_correction=is_correction,
                    user_question=clean_ut,
                    on_step_speech=step_speech_cb,
                    is_cancelled=cancel_cb,
                )

        if intent_ut:
            fallback_skill = self.skills.get("web-novel-research-sop")
            turn_state.allowed_servers = {"shengban_web_mcp"}
            web_res = self._call_mcp("shengban_web_mcp", "web_direct_search", {"query": intent_ut}, turn_state, fallback_skill)
            return self._finalize_output(web_res, is_correction=is_correction)

        return self._finalize_output({"ok": False, "error": "我没太听清你想让我做什么，按住空格再跟我说一遍好不好？"})
