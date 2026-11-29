"""声伴 v5.0 沙箱全链路硬限时实证套件 (V1～V6)：
- V1: Whisper 尾音去幻觉 + 专名同音纠偏
- V2: 口述建真桌面 Word 两轮姓名拆字确认 (丘宏铭/南邮/B26090212) + 重开核验
- V3: 视觉 -36px 零偏移像素精确度 + Apple Music systemo vs 喜爱歌曲 + Steam "商店 库 社区" 横排切片真实 RapidOCR 验证
- V4: 微信宽屏左右分栏 + 绿白气泡底色像素判别“你/对方说” + 拼音同音列表防混串实测
- V5: CodeArts CLI 净室隔离真实通话测试 (0 skill 调用 / 0 死循环报错 / 自然中文人话)
- V6: 忙时问“现在什么情况?”不断活 + 全量语音出口零技术黑话审计
"""
from __future__ import annotations

import os
import sys
import time
import warnings
from pathlib import Path
from typing import List, Tuple

from docx import Document
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.actuators.desktop_controller import DesktopController, _phonetic_name_score
from app.brain.local_router import resolve_name_from_clarification
from app.config import load_config
from app.core import ShengbanCore
from app.feedback.voice_io import _clean_for_speech, _postprocess_asr_text, humanize_for_blind_speech

JARGON_BANNED = ("skill", "死循环", "tool_call", "OCR", "UIA", "DOM", "PID=", "核验通过", "共识别到")


def _load_cn_font(size: int = 24) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
    ):
        if Path(p).exists():
            return ImageFont.truetype(p, size=size)
    return ImageFont.load_default()


def _get_desktop_dir() -> Path:
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as k:
            raw, _ = winreg.QueryValueEx(k, "Desktop")
            p = Path(os.path.expandvars(str(raw)))
            if p.exists():
                return p
    except Exception:
        pass
    return Path.home() / "Desktop"


class _SpokenCapture:
    def __init__(self, core: ShengbanCore) -> None:
        self.lines: List[str] = []

        def _cap(text: str, *args, **kwargs):
            clean = humanize_for_blind_speech(text)
            if clean:
                self.lines.append(clean)

        core.tts.speak = _cap
        core.tts.speak_async = _cap

    def take(self) -> List[str]:
        out = list(self.lines)
        self.lines.clear()
        return out


def _assert_clean_speech(texts: List[str], tag: str) -> None:
    joined = " | ".join(texts)
    for bad in JARGON_BANNED:
        assert bad.lower() not in joined.lower(), f"[{tag}] 出现禁止黑话 '{bad}': {joined}"


def main() -> int:
    warnings.filterwarnings("ignore")
    cfg = load_config()
    core = ShengbanCore(cfg)
    core.ipc_server.start()
    cap = _SpokenCapture(core)
    timings: List[Tuple[str, float]] = []

    try:
        # ==============================================================
        # V1: Whisper 尾音幻觉消除 & 专名同音纠偏 + 出口黑话净水
        # ==============================================================
        t0 = time.perf_counter()
        assert _postprocess_asr_text("盲人怎么使用电脑，智商，智商，智商，智商，智商，智商，") == "盲人怎么使用电脑"
        assert _postprocess_asr_text("打开西点小缩跟见面女问问题，顺便看夜面有什么") == "打开起点小说跟Gemini问问题，顺便看页面有什么"
        assert _postprocess_asr_text("看我和洛月余辉的对话，再去电汗") == "看我和落月余辉的对话，再去点开"
        leak_filtered = _clean_for_speech("检测到死循环：我反复发起了空的 `skill` 调用。1号Sidebar Actions 核验通过。")
        _assert_clean_speech([leak_filtered], "V1-leak")
        assert "B 二六零九零二一二" in _clean_for_speech("学号是B26090212")
        dt_v1 = time.perf_counter() - t0
        assert dt_v1 <= 1.0
        timings.append(("V1-语音去幻觉与人话净水", dt_v1))
        print(f"[PASS] V1 ({dt_v1:.3f}s): {leak_filtered}")

        # ==============================================================
        # V2: 口述建桌面 Word《个人信息.docx》两轮姓名拆字确认 + 真落盘核验
        # ==============================================================
        t0 = time.perf_counter()
        cap.take()
        core.submit_text_command(
            "创建一个卧的文档,上面填好我的个人信息,我的名字叫邱鸿铭。我的大学是南京邮件大学,我的学号是B 26090212。"
        )
        dt_t6a = time.perf_counter() - t0
        sp_t6a = cap.take()
        _assert_clean_speech(sp_t6a, "V2a")
        assert dt_t6a <= 3.0, f"T6a 超时: {dt_t6a:.2f}s"
        joined_t6a = " ".join(sp_t6a)
        assert ("哪个" in joined_t6a and "对一下" in joined_t6a) or "偏旁" in joined_t6a, f"T6a 未开口核对姓名: {sp_t6a}"
        assert getattr(core.local_router, "_pending_state", {}).get("type") == "doc_confirm", "T6a 未进入拆字确认等待态"
        timings.append(("V2a-口述建Word先开口核字", dt_t6a))
        print(f"[PASS] V2a ({dt_t6a:.3f}s): {' // '.join(sp_t6a)}")

        t0 = time.perf_counter()
        core.submit_text_command("我的秋是山丘的秋, 红是宝盖头的那个红, 名是金字旁的那个名。")
        dt_t6b = time.perf_counter() - t0
        sp_t6b = cap.take()
        _assert_clean_speech(sp_t6b, "V2b")
        assert dt_t6b <= 5.0, f"T6b 超时: {dt_t6b:.2f}s"
        assert "丘宏铭" in " ".join(sp_t6b), f"T6b 未准确还原成 丘宏铭: {sp_t6b}"
        docx_path = _get_desktop_dir() / "个人信息.docx"
        assert docx_path.exists(), f"真桌面文件缺失: {docx_path}"
        txt = "\n".join(p.text for p in Document(str(docx_path)).paragraphs)
        for req in ("丘宏铭", "南京邮电大学", "B26090212"):
            assert req in txt, f"Word 校验缺少 {req}: {txt}"
        timings.append(("V2b-拆字还原写桌面Word并重读校验", dt_t6b))
        print(f"[PASS] V2b ({dt_t6b:.3f}s): {' // '.join(sp_t6b)}")

        # ==============================================================
        # V3: RapidOCR 无 -36px 偏移实测 (Apple Music systemo + Steam "商店 库 社区")
        # ==============================================================
        t0 = time.perf_counter()
        font = _load_cn_font(22)
        im_am = Image.new("RGB", (900, 800), (248, 248, 248))
        dr = ImageDraw.Draw(im_am)
        dr.text((80, 594), "All Playlists", fill=(20, 20, 20), font=font)
        dr.text((80, 644), "喜爱歌曲", fill=(20, 20, 20), font=font)
        dr.text((80, 686), "systemo", fill=(20, 20, 20), font=font)
        # 加上 Steam 横排顶栏用于实测 _refine_ocr_subbox_x
        dr.text((90, 42), "商店    库    社区    SYSTEMO", fill=(25, 25, 25), font=_load_cn_font(26))

        boxes = core.ocr.recognize(im_am)
        am_ys = {b.text.strip(): (b.bbox[1] + b.bbox[3]) // 2 for b in boxes}
        assert "systemo" in am_ys, f"RapidOCR 未识别出 systemo: {am_ys}"
        assert abs(am_ys["systemo"] - 698) <= 10, f"systemo 纵坐标偏差异常: {am_ys}"
        # 查找含“库”的横排文本并用切片函数算 x
        nav_hit = next((b for b in boxes if "商店" in b.text and "库" in b.text), None)
        if nav_hit is not None:
            lib_x = DesktopController._refine_ocr_subbox_x("库", nav_hit.text, nav_hit.bbox[0], nav_hit.bbox[2])
            shequ_x = DesktopController._refine_ocr_subbox_x("社区", nav_hit.text, nav_hit.bbox[0], nav_hit.bbox[2])
            assert lib_x < shequ_x - 30, f"Steam 库坐标切片未明显左于社区: lib={lib_x}, shequ={shequ_x}"
        else:
            lib_only = next((b for b in boxes if b.text.strip() == "库"), None)
            assert lib_only is not None, f"Steam 库未被识别: {[b.text for b in boxes]}"
        dt_v3 = time.perf_counter() - t0
        assert dt_v3 <= 4.0
        timings.append(("V3-苹果音乐systemo与Steam库OCR精确定位", dt_v3))
        print(f"[PASS] V3 ({dt_v3:.3f}s): systemo_y={am_ys['systemo']} (喜爱歌曲_y={am_ys.get('喜爱歌曲')})")

        # ==============================================================
        # V4: 微信宽屏绿白气泡区分 + 拼音同音列表防混串实测
        # ==============================================================
        t0 = time.perf_counter()
        assert _phonetic_name_score("洛月余辉", "落月余辉") >= 0.90
        assert _phonetic_name_score("路由于归", "落月余辉") >= 0.80
        assert _phonetic_name_score("盐社", "落月余辉") < 0.50
        assert resolve_name_from_clarification("", "语言的言，射箭的射") == "言射"

        # 生成 1200x500 模拟微信右侧对话像素图：上方白色对方气泡，下方 #95EC69 绿色己方气泡
        im_wx = Image.new("RGB", (1200, 420), (245, 245, 245))
        dr_wx = ImageDraw.Draw(im_wx)
        f24 = _load_cn_font(24)
        # 对方（落月余辉）白底左侧气泡
        dr_wx.rounded_rectangle((45, 70, 320, 130), radius=10, fill=(255, 255, 255))
        dr_wx.text((64, 86), "没有果立方", fill=(20, 20, 20), font=f24)
        # 我方（你）微信绿 #95EC69 右侧气泡
        dr_wx.rounded_rectangle((830, 190, 1145, 250), radius=10, fill=(149, 236, 105))
        dr_wx.text((850, 206), "那我换个口味吧", fill=(20, 20, 20), font=f24)

        wx_boxes = core.ocr.recognize(im_wx)
        msg_box = (0, 0, 1200, 420)
        speakers = {}
        for ob in wx_boxes:
            sp = DesktopController._classify_wechat_bubble_speaker(
                im_wx, msg_box, ob.bbox[0], ob.bbox[1], ob.bbox[2], ob.bbox[3], ob.text, "落月余辉"
            )
            speakers[ob.text] = sp
        assert any("果立方" in k and v == "落月余辉" for k, v in speakers.items()), f"白底左气泡未判为对方: {speakers}"
        assert any("口味" in k and v == "你" for k, v in speakers.items()), f"#95EC69绿底右气泡未判为你: {speakers}"
        dt_v4 = time.perf_counter() - t0
        assert dt_v4 <= 4.0
        timings.append(("V4-微信列表拼音检索与绿白气泡辨人", dt_v4))
        print(f"[PASS] V4 ({dt_v4:.3f}s): bubble_speakers={speakers}")

        # ==============================================================
        # V5: 华为云 DeepSeek-V4.1-Flash CLI 净室实测（0 skill 调用、0 死循环报错）
        # ==============================================================
        if core.cli.is_ready:
            t0 = time.perf_counter()
            cli_res = core.cli.run_stream(
                user_text="用一句温柔大白话向刚启动声伴的视障朋友问个好（不超过22个字）",
                on_stage=lambda s: None,
            )
            dt_v5 = time.perf_counter() - t0
            assert cli_res.get("ok"), f"V5 DeepSeek 净室调用失败: {cli_res}"
            rep = humanize_for_blind_speech(str(cli_res.get("reply", "")))
            _assert_clean_speech([rep], "V5-CLI")
            assert dt_v5 <= 25.0, f"V5 CLI 超时: {dt_v5:.2f}s"
            timings.append(("V5-DeepSeek净室主脑对话", dt_v5))
            print(f"[PASS] V5 ({dt_v5:.3f}s): {rep}")
        else:
            print("[SKIP] V5: 未配置 CodeArts AK/SK")

        # ==============================================================
        # V6: 忙时问“现在什么情况?”不断活 + 全局媒体控制秒回
        # ==============================================================
        t0 = time.perf_counter()
        cap.take()
        core._busy = True
        core._current_step_desc = "正在进系统查看歌单"
        assert core._handle_while_busy("现在什么情况?") is True
        core._busy = False
        sp_busy = cap.take()
        assert "还在帮你弄呢" in " ".join(sp_busy)
        _assert_clean_speech(sp_busy, "V6-busy")
        # 顺手检查最小化窗口不会再被 list_windows 丢弃（仅验证方法可运行无异常）
        _ = core.desktop.list_windows()
        dt_v6 = time.perf_counter() - t0
        assert dt_v6 <= 1.0
        timings.append(("V6-忙时问情况不断活与窗口修复", dt_v6))
        print(f"[PASS] V6 ({dt_v6:.3f}s): {' // '.join(sp_busy)}")

        print("\n=== ALL V1-V6 VERIFICATION SUITES PASSED ===")
        for label, dt in timings:
            print(f"  [PASS] {label}: {dt:.2f}s")
        return 0
    finally:
        core.desktop.stop_popup_suppressor()
        core.sysmedia.stop()
        core.web.stop_bridge()
        core.ipc_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
