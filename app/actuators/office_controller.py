"""场景一执行器：办公查表核算与 Word 文档安全写入、实证核验与快照回滚。"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import openpyxl
from docx import Document

from app.config import AppConfig, resolve_path
from app.events import strip_emoji
from app.safety.confirm_gate import ConfirmGate
from app.safety.snapshot_mgr import SnapshotManager

logger = logging.getLogger("shengban.actuators.office")


def _parse_number(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "").replace("￥", "").replace("¥", "").replace("元", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


class OfficeController:
    """处理 Excel 核对汇总、Word 安全追加写入、前后快照备份与结果实证核验。"""

    def __init__(
        self,
        cfg: AppConfig,
        confirm_gate: ConfirmGate,
        snapshots: SnapshotManager,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.confirm = confirm_gate
        self.snapshots = snapshots
        self.progress_cb = progress_cb
        self.demo_dir = resolve_path(cfg.get("desktop.demo_workspace", "demo_files"))

    def _emit_progress(self, text: str) -> None:
        if self.progress_cb:
            self.progress_cb(strip_emoji(text))

    def _search_roots(self) -> List[Path]:
        home = Path.home()
        roots = [
            self.demo_dir,
            home / "Desktop",
            home / "Documents",
            home / "Downloads",
        ]
        return [r for r in roots if r.exists()]

    def find_file(self, query: str, exts: tuple[str, ...]) -> Optional[Path]:
        """按路径或自然语言文件名（如“3月份报销表”“月度汇总”）自动定位本地文件。"""
        q = query.strip().strip("《》\"'")
        direct = Path(q)
        if direct.exists() and direct.is_file():
            return direct.resolve()
        rel_demo = self.demo_dir / q
        if rel_demo.exists() and rel_demo.is_file():
            return rel_demo.resolve()

        # 模糊关键词匹配，优先 demo_files 与桌面
        tokens = [t for t in re.split(r"[\s,，。、的里中]+", q) if t and t not in ("文件", "表格", "文档", "表")]
        best_match: Optional[tuple[int, Path]] = None
        for root_idx, root in enumerate(self._search_roots()):
            for ext in exts:
                for p in root.glob(f"*{ext}"):
                    if p.name.startswith("~$"):
                        continue
                    stem = p.stem.lower()
                    score = 0
                    if q.lower() in stem:
                        score += 50
                    for tok in tokens:
                        if tok.lower() in stem:
                            score += 12
                    # 中文片段双向包含
                    for ch_seg in re.findall(r"[\u4e00-\u9fff0-9]{2,}", q):
                        if ch_seg in p.stem:
                            score += 15
                    if score > 0:
                        # 越靠前的目录（demo_files/Desktop）加权越高
                        total = score + (10 - root_idx * 2)
                        if best_match is None or total > best_match[0]:
                            best_match = (total, p.resolve())
        return best_match[1] if best_match else None

    def inspect_excel(self, file_query: str) -> Dict[str, Any]:
        """读取表格概览：工作表、列名、行数（适配报名表查列、报销表概览等）。"""
        path = self.find_file(file_query, (".xlsx", ".xlsm"))
        if not path:
            return {
                "ok": False,
                "error": f"我在桌面和常用文件夹里翻了一圈，没找到叫“{file_query}”的表格。要不你跟我说说它存在哪儿，我去那儿给你找？",
            }

        self._emit_progress(f"正在看《{path.name}》的表头")
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        try:
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
        finally:
            wb.close()

        headers = [str(c).strip() for c in rows[0] if c is not None] if rows else []
        data_rows = max(0, len(rows) - 1)
        return {
            "ok": True,
            "path": str(path),
            "filename": path.name,
            "sheet": ws.title,
            "columns": headers,
            "column_count": len(headers),
            "data_row_count": data_rows,
            "summary": f"帮你看了一眼《{path.name}》，里面一共有 {data_rows} 行数据，表头分别是：{'、'.join(headers)}。",
        }

    def analyze_excel(
        self,
        file_query: str,
        target_column: str = "",
        category_filter: str = "",
    ) -> Dict[str, Any]:
        """精准核算 Excel 表格指定列或指定类别的金额/数值总额，并实时报出进度。"""
        path = self.find_file(file_query, (".xlsx", ".xlsm"))
        if not path:
            return {
                "ok": False,
                "error": f"我在桌面和常用文件夹里没找到叫“{file_query}”的表格，没法直接算。要不你跟我说说它放在哪儿了？",
            }

        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        try:
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
        finally:
            wb.close()

        if len(rows) < 2:
            return {"ok": False, "error": f"表格《{path.name}》没有可核算的数据行。"}

        headers = [str(c).strip() if c is not None else f"第{i + 1}列" for i, c in enumerate(rows[0])]
        data_rows = [r for r in rows[1:] if any(v is not None and str(v).strip() != "" for v in r)]

        # 1. 定位数值列（优先匹配 target_column，其次“金额/费用/合计/总额/报销/数值”）
        val_col_idx: Optional[int] = None
        if target_column:
            for idx, h in enumerate(headers):
                if target_column in h or h in target_column:
                    val_col_idx = idx
                    break
        if val_col_idx is None:
            for kw in ("金额", "费用", "总额", "小计", "单价", "报销"):
                for idx, h in enumerate(headers):
                    if kw in h:
                        val_col_idx = idx
                        break
                if val_col_idx is not None:
                    break
        if val_col_idx is None:
            # 找数字占比最高的列
            best = (-1, -1)
            for idx in range(len(headers)):
                cnt = sum(1 for r in data_rows if idx < len(r) and _parse_number(r[idx]) is not None)
                if cnt > best[0]:
                    best = (cnt, idx)
            val_col_idx = best[1] if best[0] > 0 else 0

        col_num_1based = val_col_idx + 1
        col_name = headers[val_col_idx] if val_col_idx < len(headers) else f"第{col_num_1based}列"

        self._emit_progress(f"正在核算第 {col_num_1based} 列（{col_name}），共 {len(data_rows)} 行")

        # 2. 逐行筛选并求和（若 category_filter 非空且不等于列名，则在整行文本中过滤，如“差旅费”）
        use_row_filter = bool(category_filter) and (category_filter not in col_name)
        matched_values: List[float] = []
        matched_rows = 0
        for row in data_rows:
            if use_row_filter:
                row_text = " ".join(str(c) for c in row if c is not None)
                if category_filter not in row_text:
                    continue
            if val_col_idx < len(row):
                num = _parse_number(row[val_col_idx])
                if num is not None:
                    matched_values.append(num)
                    matched_rows += 1

        total = round(sum(matched_values), 2)
        total_str = f"{total:,.2f}".rstrip("0").rstrip(".")
        label = category_filter or col_name

        summary = (
            f"帮你把《{path.name}》从头到尾算了一遍，里面的{label}一共是 {matched_rows} 笔，加起来总共 {total_str} 元。"
        )
        return {
            "ok": True,
            "path": str(path),
            "filename": path.name,
            "column_index": col_num_1based,
            "column_name": col_name,
            "total_rows": len(data_rows),
            "matched_rows": matched_rows,
            "label": label,
            "total": total,
            "total_formatted": total_str,
            "summary": summary,
        }

    def read_word(self, file_query: str) -> Dict[str, Any]:
        path = self.find_file(file_query, (".docx",))
        if not path:
            return {"ok": False, "error": f"未找到与“{file_query}”匹配的 Word 文档。"}
        self._emit_progress(f"正在读取文档《{path.name}》")
        doc = Document(str(path))
        paras = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        preview = "；".join(paras[-3:]) if paras else "文档当前为空"
        return {
            "ok": True,
            "path": str(path),
            "filename": path.name,
            "paragraph_count": len(paras),
            "tail_preview": preview,
            "summary": f"《{path.name}》共有 {len(paras)} 段文字，末尾内容为：{preview}",
        }

    def append_word_summary(
        self,
        file_query: str,
        content_to_append: str,
        confirm_description: Optional[str] = None,
    ) -> Dict[str, Any]:
        """敏感写入闭环：留存快照 -> 双震硬拦截确认 -> 写入 Word -> 重开文件实证核验。"""
        path = self.find_file(file_query, (".docx",))
        if not path:
            return {
                "ok": False,
                "error": f"我在常用文件夹里没找到叫“{file_query}”的文档，没法往里添内容。要不你告诉我它存在哪儿，或者干脆新建一份？",
            }

        clean_content = strip_emoji(content_to_append).strip()
        confirm_msg = (
            strip_emoji(confirm_description)
            if confirm_description
            else f"我要往《{path.name}》末尾添上这句：{clean_content}。添完要是觉得不合适，连按两下退出键就能撤回"
        )

        # 1. 硬拦截双震确认（AI 无法跳过！）
        approved = self.confirm.request_confirmation(
            action_type="word_write",
            summary=confirm_msg,
            details={"file": str(path), "content": clean_content},
        )
        if not approved:
            return {
                "ok": False,
                "cancelled": True,
                "error": f"好嘞，那就先不往《{path.name}》里写了，原文档一点没动。",
            }

        # 2. 操作前自动留存字节级快照
        snap = self.snapshots.snapshot_file(path, description=f"写入《{path.name}》末尾")
        self._emit_progress(f"留好备份啦，正往《{path.name}》里添内容")

        # 3. 执行写入
        doc = Document(str(path))
        before_count = len([p for p in doc.paragraphs if p.text.strip()])
        doc.add_paragraph(clean_content)
        doc.save(str(path))

        # 4. 独立重新打开文件做实证核验（方案第五节点：结果实证核验）
        verify_doc = Document(str(path))
        after_paras = [p.text.strip() for p in verify_doc.paragraphs if p.text.strip()]
        verified = bool(after_paras and clean_content in after_paras[-1])

        if not verified:
            return {
                "ok": False,
                "error": f"奇怪，我写完回头打开《{path.name}》检查时末尾没看到那句话，不过我提前留好备份了，可以再试一次。",
                "snapshot_id": snap.snap_id,
            }

        return {
            "ok": True,
            "verified": True,
            "path": str(path),
            "filename": path.name,
            "before_paragraphs": before_count,
            "after_paragraphs": len(after_paras),
            "written_text": clean_content,
            "snapshot_id": snap.snap_id,
            "summary": f"已经帮你把刚才那段话稳稳当当添到《{path.name}》末尾存好啦，万一想反悔，连按两下退出键我就能帮你撤回来。",
        }
