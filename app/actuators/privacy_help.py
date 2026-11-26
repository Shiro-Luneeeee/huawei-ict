"""细节 04：隐私打码脱敏截图求助工具。

自动定位当前屏幕中的密码框（Windows UIA IsPassword）以及 OCR 识别出的
手机号、身份证号、银行卡号、验证码、邮箱、金额隐私区，施加高斯模糊与遮盖标记后导出。
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageGrab

from app.actuators.ocr_engine import OCREngine
from app.config import AppConfig, resolve_path

logger = logging.getLogger("shengban.actuators.privacy")

_SENSITIVE_PATTERNS = [
    re.compile(r"\b1[3-9]\d{9}\b"),                          # 手机号
    re.compile(r"\b\d{17}[\dXx]\b"),                         # 身份证号
    re.compile(r"\b\d{16,19}\b"),                            # 银行卡号
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),  # 邮箱
    re.compile(r"(密码|口令|验证码|支付密码|卡号|余额|身份证)"),      # 隐私标签行
]


class PrivacyHelpCapturer:
    def __init__(self, cfg: AppConfig, ocr_engine: OCREngine) -> None:
        self.cfg = cfg
        self.ocr = ocr_engine
        self.export_dir = resolve_path(cfg.get("safety.help_export_dir", "data/help_exports"))
        self.export_dir.mkdir(parents=True, exist_ok=True)

    def _find_uia_password_rects(self) -> List[Tuple[int, int, int, int]]:
        rects: List[Tuple[int, int, int, int]] = []
        try:
            from pywinauto import Desktop
            win = Desktop(backend="uia").top_window()
            for ctrl in win.descendants(control_type="Edit"):
                try:
                    if getattr(ctrl.element_info, "is_password", False) or "密码" in (ctrl.window_text() or ""):
                        r = ctrl.rectangle()
                        if r.width() > 5 and r.height() > 5:
                            rects.append((r.left, r.top, r.right, r.bottom))
                except Exception:
                    continue
        except Exception:
            pass
        return rects

    def capture_redacted(self, source_image: Image.Image | None = None) -> Dict[str, Any]:
        if source_image is not None:
            img = source_image.convert("RGB")
        else:
            try:
                img = ImageGrab.grab(all_screens=False)
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"当前桌面可能处于锁屏或系统权限弹窗界面，暂时无法截屏（{exc}）。",
                }
        w, h = img.size
        redact_boxes: List[Tuple[int, int, int, int]] = []

        # 1. 系统密码框检测
        redact_boxes.extend(self._find_uia_password_rects())

        # 2. OCR 敏感信息检测
        try:
            ocr_boxes = self.ocr.recognize(img)
            for box in ocr_boxes:
                if any(pat.search(box.text) for pat in _SENSITIVE_PATTERNS):
                    l, t, r, b = box.bbox
                    pad = 8
                    redact_boxes.append((max(0, l - pad), max(0, t - pad), min(w, r + pad), min(h, b + pad)))
        except Exception as exc:
            logger.warning("脱敏截屏 OCR 扫描异常: %s", exc)

        # 3. 执行强高斯模糊 + 哑光青黛遮罩框
        out = img.copy()
        draw = ImageDraw.Draw(out)
        for (l, t, r, b) in redact_boxes:
            if r <= l or b <= t:
                continue
            crop = out.crop((l, t, r, b)).filter(ImageFilter.GaussianBlur(radius=18))
            out.paste(crop, (l, t))
            draw.rectangle([l, t, r, b], outline=(20, 99, 92), width=2)

        filename = f"shengban_help_{time.strftime('%Y%m%d_%H%M%S')}.png"
        save_path = self.export_dir / filename
        out.save(save_path, format="PNG")

        return {
            "ok": True,
            "path": str(save_path),
            "filename": filename,
            "redacted_count": len(redact_boxes),
            "summary": (
                f"已生成隐私脱敏求助截图，自动模糊遮盖了 {len(redact_boxes)} 处隐私区域，"
                f"保存在求助目录 {filename}，可转发亲友协助查看。"
            ),
        }
