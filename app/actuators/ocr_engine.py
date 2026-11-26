"""统一 OCR 视觉定位补位引擎（优先华为云 OCR，未配置时自动走本地 RapidOCR ONNX）。"""
from __future__ import annotations

import base64
import io
import json
import logging
import ssl
import threading
from dataclasses import dataclass
from typing import List, Tuple

import httpx
import numpy as np
from PIL import Image

from app.config import AppConfig
from app.feedback.huawei_signer import sign_huawei_request

logger = logging.getLogger("shengban.ocr")


@dataclass
class OCRBox:
    text: str
    bbox: Tuple[int, int, int, int]  # (left, top, right, bottom) in image coords
    confidence: float = 1.0
    x_ratio: float = 0.5             # 归一化横向位置 0.0(左) .. 1.0(右)
    y_ratio: float = 0.5


class OCREngine:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self._rapid = None
        self._lock = threading.Lock()
        self._huawei_ocr_disabled = False
        self.active_backend = "huawei_ocr" if self.use_huawei_ocr() else "rapidocr"

    def use_huawei_ocr(self) -> bool:
        if self._huawei_ocr_disabled:
            return False
        pref = str(self.cfg.get("ocr.provider", "auto")).lower()
        return pref in ("auto", "huawei_ocr") and self.cfg.has_huawei_cloud_auth

    def _ensure_rapid(self):
        with self._lock:
            if self._rapid is None:
                from rapidocr_onnxruntime import RapidOCR
                self._rapid = RapidOCR()
            return self._rapid

    def recognize(self, image: Image.Image) -> List[OCRBox]:
        if image is None:
            return []
        w, h = image.size
        if w <= 0 or h <= 0:
            return []

        if self.use_huawei_ocr():
            try:
                boxes = self._recognize_huawei(image, w, h)
                if boxes is not None:
                    self.active_backend = "huawei_ocr"
                    return boxes
            except Exception as exc:
                self._huawei_ocr_disabled = True
                logger.warning("华为云 OCR 接口不可用，本会话已自动熔断并秒切本地 RapidOCR: %s", exc)

        return self._recognize_rapid(image, w, h)

    def _recognize_huawei(self, image: Image.Image, w: int, h: int) -> List[OCRBox]:
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=88)
        b64_img = base64.b64encode(buf.getvalue()).decode("ascii")
        url = (
            f"https://ocr.{self.cfg.huawei_region}.myhuaweicloud.com"
            f"/v2/{self.cfg.huawei_project_id}/ocr/general-text"
        )
        body = json.dumps({"image": b64_img, "detect_direction": False}).encode("utf-8")
        headers = sign_huawei_request("POST", url, self.cfg.huawei_ak, self.cfg.huawei_sk, body)
        ctx = ssl.create_default_context()
        if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
            ctx.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        try:
            ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        except Exception:
            pass
        with httpx.Client(verify=ctx, trust_env=False, timeout=12.0) as client:
            resp = client.post(url, content=body, headers=headers)
            resp.raise_for_status()
            data = resp.json()

        boxes: List[OCRBox] = []
        for item in data.get("result", {}).get("words_block_list", []):
            text = str(item.get("words", "")).strip()
            pts = item.get("location", [])
            if not text or len(pts) < 4:
                continue
            xs = [int(p[0]) for p in pts]
            ys = [int(p[1]) for p in pts]
            l, t, r, b = min(xs), min(ys), max(xs), max(ys)
            boxes.append(
                OCRBox(
                    text=text,
                    bbox=(l, t, r, b),
                    confidence=float(item.get("confidence", 1.0)),
                    x_ratio=((l + r) / 2.0) / float(w),
                    y_ratio=((t + b) / 2.0) / float(h),
                )
            )
        return boxes

    def _recognize_rapid(self, image: Image.Image, w: int, h: int) -> List[OCRBox]:
        engine = self._ensure_rapid()
        arr = np.array(image.convert("RGB"))
        result, _ = engine(arr)
        self.active_backend = "rapidocr"
        boxes: List[OCRBox] = []
        if not result:
            return boxes
        for item in result:
            pts, text, conf = item[0], str(item[1]).strip(), float(item[2])
            if not text:
                continue
            xs = [int(p[0]) for p in pts]
            ys = [int(p[1]) for p in pts]
            l, t, r, b = min(xs), min(ys), max(xs), max(ys)
            boxes.append(
                OCRBox(
                    text=text,
                    bbox=(l, t, r, b),
                    confidence=conf,
                    x_ratio=((l + r) / 2.0) / float(w),
                    y_ratio=((t + b) / 2.0) / float(h),
                )
            )
        return boxes
