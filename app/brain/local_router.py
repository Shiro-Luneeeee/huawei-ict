"""本地直连自然语言意图路由引擎（零配置即可全流程实测三大场景，复用同一套工具、双震拦截与快照机制）。

当 CodeArts CLI 尚未配置华为云 AK/SK 或处于离线测试环境时，自动承接自然中文口语指令，
保证用户开箱按住空格即可完整体验：
- 场景 1：办公查表核算 + 双震拦截写 Word 汇总 + 核验撤回
- 场景 2：网页去噪 + 1/2/3 号直连操作 + 熟路模板 + 结算双震拦截
- 场景 3：桌面窗口置顶放大 + UIA/OCR 双层控窗 + 微信附件定位 + 隐私打码截图求助
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, Optional

from app.events import strip_emoji

_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _extract_number(text: str, pattern: str) -> Optional[int]:
    m = re.search(pattern, text)
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    return _CN_NUM.get(raw)


class LocalFallbackRouter:
    """直接调度本地 MCP 工具执行器，实时产生阶段进度流与真实结果核验。"""

    def __init__(self, tool_executor: Callable[[str, Dict[str, Any]], Dict[str, Any]]) -> None:
        self.exec_tool = tool_executor
        self._last_excel_result: Optional[Dict[str, Any]] = None

    def route_and_execute(
        self,
        utterance: str,
        on_stage: Callable[[str], None],
        is_cancelled: Callable[[], bool],
    ) -> Dict[str, Any]:
        text = strip_emoji(utterance).strip()
        if not text:
            return {"ok": False, "error": "没有听清您的指令，请按住空格再说一次。"}

        # 0. 日常打招呼 / 连通试麦
        if any(k in text for k in ("你好", "您好", "在吗", "听得到", "听得见", "测试麦克风")) and len(text) <= 12:
            return {
                "ok": True,
                "summary": "我在呢，听得特别清楚。您想看看现在这个页面，还是查表格、找文件，直接跟我说就行。",
            }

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
        for name in ("微信", "记事本", "浏览器", "谷歌浏览器", "表格", "文档", "音乐", "Word", "Excel", "Chrome", "Edge"):
            if name.lower() in text.lower():
                return name
        return ""
