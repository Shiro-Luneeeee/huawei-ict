"""文档听书、双文档抓差异、口述直出体面排版 Word 与全盘模糊找文件控制器。"""
from __future__ import annotations

import difflib
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt, RGBColor

from app.config import AppConfig, resolve_path
from app.events import strip_emoji
from app.safety.snapshot_mgr import SnapshotManager

logger = logging.getLogger("shengban.actuators.docs")

_SUPPORTED_EXTS = {".pdf", ".docx", ".txt", ".md", ".csv", ".xlsx"}


class DocumentController:
    """让视障用户无障碍精读 PDF/Word 长文、横向对比两版文档、一键生成体面排版文档及全盘找旧文件。"""

    def __init__(
        self,
        cfg: AppConfig,
        snapshots: SnapshotManager,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.snapshots = snapshots
        self.progress_cb = progress_cb
        self._last_doc_path: Optional[Path] = None
        self._last_sections: List[Dict[str, str]] = []

    def _emit_progress(self, text: str) -> None:
        if self.progress_cb:
            self.progress_cb(strip_emoji(text))

    def _search_roots(self) -> List[Path]:
        home = Path.home()
        dirs = [
            resolve_path(self.cfg.get("desktop.demo_workspace", "demo_files")),
            self._get_desktop_dir(),
            home / "Desktop",
            home / "Downloads",
            home / "Documents",
        ]
        for wx_pat in (home / "Documents" / "WeChat Files", home / "Documents" / "xwechat_files"):
            if wx_pat.exists():
                for sub in wx_pat.glob("*/FileStorage/File"):
                    dirs.append(sub)
                for sub in wx_pat.glob("*/msg/file"):
                    dirs.append(sub)
        unique: List[Path] = []
        seen = set()
        for d in dirs:
            if d.exists():
                key = str(d.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    unique.append(d)
        return unique

    @staticmethod
    def _get_desktop_dir() -> Path:
        """获取 Windows 真实桌面路径（兼容 OneDrive 重定向桌面与标准桌面）。"""
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as k:
                raw_val, _ = winreg.QueryValueEx(k, "Desktop")
                expanded = Path(os.path.expandvars(str(raw_val)))
                if expanded.exists():
                    return expanded
        except Exception:
            pass
        return Path.home() / "Desktop"

    def _resolve_doc_path(self, file_query: str) -> Optional[Path]:
        q = (file_query or "").strip().strip("《》\"'")
        if not q:
            return self._last_doc_path
        p_direct = Path(q)
        if p_direct.exists() and p_direct.is_file():
            return p_direct.resolve()

        candidates: List[Tuple[int, float, Path]] = []
        ql = q.lower()
        for root in self._search_roots():
            try:
                for p in root.rglob("*"):
                    if not p.is_file() or p.name.startswith("~$"):
                        continue
                    if p.suffix.lower() not in _SUPPORTED_EXTS:
                        continue
                    nl = p.name.lower()
                    if ql == p.stem.lower() or ql == nl:
                        candidates.append((2, p.stat().st_mtime, p))
                    elif ql in nl:
                        candidates.append((1, p.stat().st_mtime, p))
            except Exception:
                continue
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return candidates[0][2].resolve()

    @staticmethod
    def _extract_paragraphs(path: Path) -> List[str]:
        ext = path.suffix.lower()
        paras: List[str] = []
        if ext == ".pdf":
            try:
                import pymupdf
                doc = pymupdf.open(str(path))
                for page in doc:
                    txt = (page.get_text("text") or "").strip()
                    for line in txt.splitlines():
                        clean = strip_emoji(line).strip()
                        if clean:
                            paras.append(clean)
                doc.close()
            except Exception:
                from pypdf import PdfReader
                reader = PdfReader(str(path))
                for page in reader.pages:
                    txt = (page.extract_text() or "").strip()
                    for line in txt.splitlines():
                        clean = strip_emoji(line).strip()
                        if clean:
                            paras.append(clean)
        elif ext == ".docx":
            doc = Document(str(path))
            for p in doc.paragraphs:
                clean = strip_emoji(p.text).strip()
                if clean:
                    paras.append(clean)
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [strip_emoji(c.text).strip() for c in row.cells if c.text.strip()]
                    if cells:
                        paras.append(" | ".join(cells))
        elif ext in (".txt", ".md", ".csv"):
            raw = path.read_bytes()
            text = ""
            for enc in ("utf-8-sig", "utf-8", "gb18030"):
                try:
                    text = raw.decode(enc)
                    break
                except Exception:
                    continue
            for line in text.splitlines():
                clean = strip_emoji(line).strip()
                if clean:
                    paras.append(clean)
        elif ext == ".xlsx":
            import openpyxl
            wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
            ws = wb.active
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx > 120:
                    break
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    paras.append(" | ".join(vals))
            wb.close()
        return paras

    @staticmethod
    def _split_into_sections(paras: List[str]) -> List[Dict[str, str]]:
        """把长文档按标题或约 450 字语义段落切成听书章节。"""
        heading_re = re.compile(r"^(第[一二三四五六七八九十\d]+[章节条部]|#+\s+|[一二三四五六七八九十]+[、.．]|\d+\.\s+)")
        sections: List[Dict[str, str]] = []
        cur_title = "开头概览"
        cur_buf: List[str] = []
        cur_len = 0

        for p in paras:
            is_heading = bool(heading_re.match(p)) and len(p) <= 45
            if is_heading and cur_buf:
                sections.append({"title": cur_title, "text": "\n".join(cur_buf)})
                cur_title = p.lstrip("# ").strip()
                cur_buf = []
                cur_len = 0
            elif cur_len >= 480 and cur_buf:
                sections.append({"title": cur_title, "text": "\n".join(cur_buf)})
                cur_title = f"第 {len(sections) + 1} 部分"
                cur_buf = [p]
                cur_len = len(p)
            else:
                if is_heading and not cur_buf:
                    cur_title = p.lstrip("# ").strip()
                else:
                    cur_buf.append(p)
                    cur_len += len(p)
        if cur_buf:
            sections.append({"title": cur_title, "text": "\n".join(cur_buf)})
        return sections

    def read_document(
        self,
        file_query: str = "",
        section_index: Optional[int] = None,
        keyword: str = "",
    ) -> Dict[str, Any]:
        """读取本地 PDF/Word/TXT/Markdown/Excel：返回章节目录 + 首要内容或按关键词/章节精读片段。"""
        path = self._resolve_doc_path(file_query)
        if not path:
            return {"ok": False, "error": f"没在桌面、下载、文档或微信附件里找到包含“{file_query}”的文件。"}

        self._emit_progress(f"正在解析《{path.name}》文档结构")
        paras = self._extract_paragraphs(path)
        if not paras:
            return {"ok": False, "error": f"《{path.name}》里好像没有提取出可读文字（可能是纯扫描图片）。"}

        sections = self._split_into_sections(paras)
        self._last_doc_path = path
        self._last_sections = sections
        toc = [f"{i + 1}.{s['title']}" for i, s in enumerate(sections[:12])]

        # 按关键词精准追问定位（如“违约金怎么写的”）
        if keyword.strip():
            kw = keyword.strip().lower()
            hits = [p for p in paras if kw in p.lower()][:8]
            if not hits:
                return {
                    "ok": True,
                    "filename": path.name,
                    "matches": [],
                    "summary": f"我在《{path.name}》里全文搜了一遍，没有找到和“{keyword}”直接相关的段落。",
                }
            return {
                "ok": True,
                "filename": path.name,
                "matches": hits,
                "summary": f"在《{path.name}》里找到 {len(hits)} 处提到“{keyword}”的内容：{'；'.join(hits[:3])[:260]}。",
            }

        # 按章节号精读听书
        if section_index is not None:
            idx = max(1, int(section_index)) - 1
            if idx >= len(sections):
                return {"ok": False, "error": f"《{path.name}》一共只有 {len(sections)} 个部分。"}
            sec = sections[idx]
            return {
                "ok": True,
                "filename": path.name,
                "section_index": idx + 1,
                "section_title": sec["title"],
                "content": sec["text"][:1600],
                "summary": f"《{path.name}》第 {idx + 1} 部分【{sec['title']}】：{sec['text'][:240]}。",
            }

        # 默认返回全文精华预览 + 章节目录，交由大脑先提炼 3 句核心重点
        preview_text = "\n".join(paras)[:2400]
        return {
            "ok": True,
            "filename": path.name,
            "path": str(path),
            "paragraph_count": len(paras),
            "section_count": len(sections),
            "toc": toc,
            "preview_text": preview_text,
            "summary": f"已经读完《{path.name}》，一共 {len(sections)} 个部分（{'、'.join(toc[:5])}）。",
        }

    def diff_documents(self, file_a: str, file_b: str) -> Dict[str, Any]:
        """两版 Word/PDF/TXT 合同或方案横向找不同，直接列出新增、删除与修改项。"""
        pa = self._resolve_doc_path(file_a)
        pb = self._resolve_doc_path(file_b)
        if not pa:
            return {"ok": False, "error": f"没找到第一份文档“{file_a}”。"}
        if not pb:
            return {"ok": False, "error": f"没找到第二份文档“{file_b}”。"}

        self._emit_progress(f"正在逐段对比《{pa.name}》和《{pb.name}》的差异")
        lines_a = self._extract_paragraphs(pa)
        lines_b = self._extract_paragraphs(pb)

        sm = difflib.SequenceMatcher(None, lines_a, lines_b)
        changes: List[Dict[str, str]] = []
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            old_t = " ".join(lines_a[i1:i2])[:220]
            new_t = " ".join(lines_b[j1:j2])[:220]
            if tag == "replace":
                changes.append({"type": "修改", "before": old_t, "after": new_t})
            elif tag == "insert":
                changes.append({"type": "新增", "before": "", "after": new_t})
            elif tag == "delete":
                changes.append({"type": "删除", "before": old_t, "after": ""})

        if not changes:
            return {
                "ok": True,
                "file_a": pa.name,
                "file_b": pb.name,
                "diff_count": 0,
                "changes": [],
                "summary": f"对比完了，《{pa.name}》和《{pb.name}》的文字内容完全一样，没有发现修改。",
            }

        brief_items = []
        for idx, c in enumerate(changes[:5], 1):
            if c["type"] == "修改":
                brief_items.append(f"第{idx}处修改：原为“{c['before'][:45]}”，改成了“{c['after'][:45]}”")
            elif c["type"] == "新增":
                brief_items.append(f"第{idx}处新增：“{c['after'][:55]}”")
            else:
                brief_items.append(f"第{idx}处删除：“{c['before'][:55]}”")

        return {
            "ok": True,
            "file_a": pa.name,
            "file_b": pb.name,
            "diff_count": len(changes),
            "changes": changes[:15],
            "summary": f"对比《{pa.name}》和《{pb.name}》，共找出 {len(changes)} 处变动：{'；'.join(brief_items)}。",
        }

    def create_clean_word_doc(
        self,
        title: str,
        sections: Any,
        filename: str = "",
        save_dir: str = "desktop",
        content: str = "",
    ) -> Dict[str, Any]:
        """口述直出体面排版 .docx（明眼人打开也工整专业：松石青标题层级、行距舒朗、自带日期落款）。"""
        clean_title = strip_emoji(title or "声伴整理文档").strip()
        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", (filename or clean_title).strip())
        if not safe_name.endswith(".docx"):
            safe_name += ".docx"

        if save_dir == "demo":
            out_dir = resolve_path(self.cfg.get("desktop.demo_workspace", "demo_files"))
        else:
            out_dir = self._get_desktop_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = (out_dir / safe_name).resolve()

        if out_path.exists():
            self.snapshots.snapshot_file(out_path, f"覆盖生成文档《{safe_name}》")

        doc = Document()
        # 统一基础正文字体与行距
        normal_style = doc.styles["Normal"]
        normal_style.font.name = "Microsoft YaHei"
        normal_style.font.size = Pt(11)
        normal_style.font.color.rgb = RGBColor(0x1C, 0x2B, 0x29)
        normal_style.paragraph_format.line_spacing = 1.45
        normal_style.paragraph_format.space_after = Pt(6)

        # 标题与日期
        p_title = doc.add_paragraph()
        p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_title.paragraph_format.space_after = Pt(4)
        r_title = p_title.add_run(clean_title)
        r_title.bold = True
        r_title.font.size = Pt(18)
        r_title.font.color.rgb = RGBColor(0x14, 0x63, 0x5C)

        p_meta = doc.add_paragraph()
        p_meta.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_meta.paragraph_format.space_after = Pt(14)
        r_meta = p_meta.add_run(f"整理日期：{time.strftime('%Y年%m月%d日')}")
        r_meta.font.size = Pt(9.5)
        r_meta.font.color.rgb = RGBColor(0x66, 0x76, 0x73)

        # 兼容所有传参形式：dict / list / JSON字符串 / 纯字符串 / content 兜底
        raw_input = sections
        if isinstance(raw_input, str) and raw_input.strip().startswith(("[", "{")):
            try:
                import json as _json
                raw_input = _json.loads(raw_input)
            except Exception:
                pass
        if isinstance(raw_input, dict):
            raw_input = [raw_input]

        written_body_lines = 0
        if isinstance(raw_input, list):
            for sec in raw_input:
                if isinstance(sec, str):
                    for line in strip_emoji(sec).splitlines():
                        lt = line.strip()
                        if lt:
                            doc.add_paragraph(lt)
                            written_body_lines += 1
                    continue
                if not isinstance(sec, dict):
                    continue
                h = strip_emoji(str(sec.get("heading") or sec.get("title") or "")).strip()
                body = strip_emoji(
                    str(
                        sec.get("content")
                        or sec.get("body")
                        or sec.get("text")
                        or sec.get("value")
                        or ""
                    )
                ).strip()
                if h and (h != clean_title or body):
                    ph = doc.add_paragraph()
                    ph.paragraph_format.space_before = Pt(10)
                    ph.paragraph_format.space_after = Pt(4)
                    rh = ph.add_run(h)
                    rh.bold = True
                    rh.font.size = Pt(13)
                    rh.font.color.rgb = RGBColor(0x14, 0x63, 0x5C)
                for line in body.splitlines():
                    lt = line.strip()
                    if lt:
                        doc.add_paragraph(lt)
                        written_body_lines += 1
        elif isinstance(raw_input, str) and raw_input.strip():
            for line in raw_input.splitlines():
                txt = strip_emoji(line).strip()
                if txt:
                    doc.add_paragraph(txt)
                    written_body_lines += 1

        # 如果传入了独立的 content 补充字段，也补写进去
        extra_content = strip_emoji(content or "").strip()
        if extra_content:
            for line in extra_content.splitlines():
                lt = line.strip()
                if lt:
                    doc.add_paragraph(lt)
                    written_body_lines += 1

        if written_body_lines == 0:
            return {
                "ok": False,
                "error": "正文内容为空，我还没办法生成有效文档，请先确认要写进去的具体内容。",
            }

        doc.save(str(out_path))
        # 独立重开核验落盘（确保正文真写进文件而非只有标题空壳）
        verify_doc = Document(str(out_path))
        non_empty = [p.text.strip() for p in verify_doc.paragraphs if p.text.strip()]
        para_cnt = len(non_empty)
        body_check = [t for t in non_empty if t != clean_title and not t.startswith("整理日期：")]
        if not body_check:
            return {
                "ok": False,
                "error": f"文档《{out_path.name}》保存核验失败：正文未成功写入，请重试。",
            }
        return {
            "ok": True,
            "path": str(out_path),
            "filename": out_path.name,
            "paragraph_count": para_cnt,
            "verified_lines": body_check,
            "summary": f"已经帮你排好版并存成《{out_path.name}》放在{'桌面' if save_dir != 'demo' else '演示文件夹'}里啦，我又打开看了一遍，里面的内容都在：{'；'.join(body_check[:6])}。",
        }

    def fuzzy_search_files(
        self,
        keyword: str = "",
        recent_hours: float = 0.0,
        search_content: bool = False,
        limit: int = 10,
    ) -> Dict[str, Any]:
        """全盘常用目录模糊找旧文件或查近期刚下载/收到的文件（支持按时间排序与文档正文关键词搜）。"""
        kw = strip_emoji(keyword or "").strip().lower()
        now = time.time()
        min_mtime = (now - float(recent_hours) * 3600.0) if recent_hours and recent_hours > 0 else 0.0

        matches: List[Tuple[int, float, Path, str]] = []
        scanned = 0
        for root in self._search_roots():
            try:
                for p in root.rglob("*"):
                    if scanned > 1800:
                        break
                    if not p.is_file() or p.name.startswith(("~$", ".")):
                        continue
                    scanned += 1
                    st = p.stat()
                    if min_mtime and st.st_mtime < min_mtime:
                        continue

                    if not kw:
                        matches.append((1, st.st_mtime, p, "近期文件"))
                        continue

                    if kw in p.name.lower():
                        matches.append((3, st.st_mtime, p, "文件名命中"))
                        continue

                    if search_content and p.suffix.lower() in (".docx", ".txt", ".md", ".pdf") and st.st_size < 4_000_000:
                        try:
                            text_sample = "\n".join(self._extract_paragraphs(p)[:40]).lower()
                            if kw in text_sample:
                                matches.append((2, st.st_mtime, p, "正文命中"))
                        except Exception:
                            continue
            except Exception:
                continue

        matches.sort(key=lambda x: (x[0], x[1]), reverse=True)
        top = matches[:limit]
        if not top:
            hint = f"包含“{keyword}”" if keyword else f"最近 {recent_hours:.0f} 小时内"
            return {"ok": True, "files": [], "summary": f"在桌面、下载、文档和微信目录里没找到{hint}的文件。"}

        files_out = [
            {
                "index": i + 1,
                "name": p.name,
                "folder": p.parent.name,
                "path": str(p),
                "modified": time.strftime("%m-%d %H:%M", time.localtime(mt)),
                "reason": reason,
            }
            for i, (_sc, mt, p, reason) in enumerate(top)
        ]
        brief = "；".join(f"{f['index']}号《{f['name']}》（在{f['folder']}，{f['modified']}）" for f in files_out[:4])
        more = f"，后面还有 {len(files_out) - 4} 个" if len(files_out) > 4 else ""
        return {
            "ok": True,
            "files": files_out,
            "summary": f"一共找到 {len(files_out)} 个匹配文件，最新几个是：{brief}{more}。想打开或读哪一个跟我说就行。",
        }
