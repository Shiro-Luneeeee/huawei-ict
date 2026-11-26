"""声伴 v7.1 全实战任务真机验收考场（T1～T8 实机八项任务 + T9 毫秒急停与人话纠错复盘）。

用法：
  - 默认跑全套 T1–T9（建议在主桌面双击 `scripts/run_benchmark_8tasks.bat` 真机驱动微信/苹果音乐/Chrome）：
      python scripts/benchmark_live_tasks.py
  - 指定单个或若干用例（如仅测 T2 苹果音乐 us 末曲 + T9 急停纠错）：
      python scripts/benchmark_live_tasks.py --only T2,T9
"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import List, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from docx import Document

from app.config import load_config
from app.core import ShengbanCore
from app.feedback.voice_io import humanize_for_blind_speech

JARGON_BANNED = (
    "skill",
    "死循环",
    "tool_call",
    "OCR",
    "UIA",
    "DOM",
    "PID=",
    "MCP",
    "Explorer",
    "文件资源管理器",
    "cmd.exe",
    "__pycache__",
    "核验通过",
    "共识别到",
)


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


class SpokenCapture:
    """捕获每一句送入 TTS 队列的自然人话，免去朗读等待以精确计时任务执行耗时。"""

    def __init__(self, core: ShengbanCore) -> None:
        self.core = core
        self.lines: List[str] = []

        def _cap_speak(text: str, *args, **kwargs):
            clean = humanize_for_blind_speech(text)
            if clean:
                self.lines.append(clean)
                try:
                    self.core.audio.set_last_reply(clean, [], 0.0)
                except Exception:
                    pass

        core.tts.speak = _cap_speak  # type: ignore[method-assign]
        core.tts.speak_async = _cap_speak  # type: ignore[method-assign]

    def clear(self) -> List[str]:
        cur = list(self.lines)
        self.lines.clear()
        return cur


def _assert_no_jargon(texts: List[str], tag: str) -> None:
    joined = " | ".join(texts)
    for bad in JARGON_BANNED:
        if bad.lower() in joined.lower():
            raise AssertionError(f"[{tag}] 播报含禁用技术黑话 '{bad}': {joined}")


def _run_case(
    cap: SpokenCapture,
    core: ShengbanCore,
    tag: str,
    utterance: str,
    limit_sec: float,
    check_fn,
    failures: List[str],
) -> Tuple[str, float, List[str], bool]:
    cap.clear()
    t0 = time.perf_counter()
    core.submit_text_command(utterance)
    dt = time.perf_counter() - t0
    spoken = cap.clear()
    try:
        _assert_no_jargon(spoken, tag)
        if dt > limit_sec:
            raise AssertionError(f"[{tag}] 超时！耗时 {dt:.2f}s > 上限 {limit_sec:.1f}s；播报: {spoken}")
        check_fn(dt, spoken)
        print(f"[PASS] {tag} ({dt:.2f}s / <={limit_sec:.1f}s): {' // '.join(spoken)}", flush=True)
        return tag, dt, spoken, True
    except Exception as exc:
        msg = f"[FAIL] {tag} ({dt:.2f}s / <={limit_sec:.1f}s): {exc} | spoken={spoken}"
        print(msg, flush=True)
        failures.append(msg)
        return tag, dt, spoken, False


def main() -> int:
    parser = argparse.ArgumentParser(description="声伴 v7.1 真机 T1-T9 八项任务 + 急停纠错考场")
    parser.add_argument("--only", default="", help="只跑指定任务编号，逗号分隔，如 T2,T7,T9")
    args = parser.parse_args()
    only_set: Set[str] = {x.strip().upper() for x in args.only.split(",") if x.strip()}

    def _want(prefix: str) -> bool:
        return not only_set or prefix.upper() in only_set

    warnings.filterwarnings("ignore")
    cfg = load_config()
    core = ShengbanCore(cfg)
    core.ipc_server.start()
    core.mcp_hub.start()
    core.web.start_bridge()
    core.desktop.start_popup_suppressor()
    core.sysmedia.start()

    # 预热热常驻华为云大脑（全 5 组 MCP 在线）
    if core.cli.is_ready:
        t_boot = time.perf_counter()
        url = core.cli._ensure_daemon_server(wait_sec=16.0)
        print(f"[INIT] 热常驻华为云大脑就绪: {url} ({time.perf_counter() - t_boot:.2f}s)", flush=True)

    for _ in range(13):
        if core.web.extension_connected:
            break
        time.sleep(0.2)

    cap = SpokenCapture(core)
    results: List[Tuple[str, float, List[str], bool]] = []
    failures: List[str] = []

    try:
        # --------------------------------------------------------------
        # T5: 微信列表找人 + 气泡辨人 + 盐社列表核验不混串
        # --------------------------------------------------------------
        if _want("T5"):
            def _chk_t5a(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "落月余辉" in joined, f"T5a 未命中落月余辉: {joined}"
                assert ("你说" in joined or "落月余辉" in joined), f"T5a 未区分说话人: {joined}"

            results.append(_run_case(cap, core, "T5a-微信落月余辉", "打开微信，你看一下我和洛月余辉的对话记录", 35.0, _chk_t5a, failures))

            def _chk_t5b1(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "盐社" in joined or "没找到" in joined or "没看到" in joined or "同音" in joined, f"T5b-1 回复异常: {joined}"

            results.append(_run_case(cap, core, "T5b1-微信盐社防误搜", "看一下我和盐社的聊天记录", 35.0, _chk_t5b1, failures))

            def _chk_t5b2(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "搜一搜" not in joined and "中药" not in joined, f"T5b-2 误进网络搜一搜: {joined}"
                assert ("言射" in joined or "没看到" in joined or "没找到" in joined or "扫码" in joined), f"T5b-2 未正确按言射处理: {joined}"

            results.append(_run_case(cap, core, "T5b2-微信言射拆字承接", "语言的言，射箭的射", 35.0, _chk_t5b2, failures))

        # --------------------------------------------------------------
        # T2: 苹果音乐先关微信 + systemo 歌单最底末曲 us (feat. feat. Yukina) + 查询 + 暂停
        # --------------------------------------------------------------
        if _want("T2"):
            def _chk_t2a(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "systemo" in joined.lower() or "us" in joined.lower(), f"T2a 回复未提到歌单或末曲: {joined}"
                smtc = core.sysmedia.media_control("status")
                assert smtc.get("playing") is True, f"T2a SMTC 未确认真正在播: {smtc}"
                title = str(smtc.get("title") or "").lower()
                artist = str(smtc.get("artist") or "").lower()
                assert ("us" in title or "yukina" in title or "risou" in artist), (
                    f"T2a 播放歌曲不是 systemo 最底末曲 us (feat. feat. Yukina)，实际为: {smtc}"
                )

            results.append(_run_case(cap, core, "T2a-苹果音乐systemo末曲us", "关闭微信，打开苹果音乐，播放systemo的歌单的最后一首歌", 45.0, _chk_t2a, failures))

            def _chk_t2b(dt: float, spoken: List[str]):
                joined = " ".join(spoken).lower()
                assert "us" in joined or "risou" in joined or "yukina" in joined, f"T2b 查当前曲目异常: {joined}"

            results.append(_run_case(cap, core, "T2b-查询当前播放曲目", "你现在播放的是什么?", 2.5, _chk_t2b, failures))

            def _chk_t2c(dt: float, spoken: List[str]):
                smtc = core.sysmedia.media_control("status")
                assert not smtc.get("playing"), f"T2c 未能暂停音乐: {smtc}"

            results.append(_run_case(cap, core, "T2c-停掉音乐", "给我停掉", 2.5, _chk_t2c, failures))

        # --------------------------------------------------------------
        # T3: 起点搜《冬日重现》读第一章
        # --------------------------------------------------------------
        if _want("T3"):
            def _chk_t3(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "Edge" not in joined, f"T3 错用了 Edge: {joined}"
                assert len(joined) >= 50, f"T3 未念出第一章小说正文: {joined}"

            results.append(_run_case(cap, core, "T3-起点冬日重现第一章", "帮我打开西点小缩、搜索冬日重现的第一章,然后给我念", 40.0, _chk_t3, failures))

        # --------------------------------------------------------------
        # T1: 当前页面/屏幕全景感知
        # --------------------------------------------------------------
        if _want("T1"):
            def _chk_t1(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert len(joined) >= 18, f"T1 感知内容太短: {joined}"

            results.append(_run_case(cap, core, "T1-当前页面有什么", "现在夜面有什么?", 30.0, _chk_t1, failures))

        # --------------------------------------------------------------
        # T4: Gemini 缺问句零延迟追问 + 提交问题读完整答复
        # --------------------------------------------------------------
        if _want("T4"):
            def _chk_t4a(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert ("想问" in joined or "什么" in joined), f"T4a 缺参未先开口追问: {joined}"
                assert core.constrained_agent.pending_state and core.constrained_agent.pending_state.get("type") == "ai_question", "T4a 未记录 ai_question 等待态"

            results.append(_run_case(cap, core, "T4a-Gemini缺参追问", "不用了,让我打开浏览器跟见面女问一个问题", 5.0, _chk_t4a, failures))

            def _chk_t4b(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "智商" not in joined, f"T4b 尾音重复智商未清洗: {joined}"
                assert len(joined) >= 35, f"T4b 回答过短: {joined}"

            results.append(_run_case(cap, core, "T4b-Gemini提交提问读完整答复", "盲人怎么使用电脑，智商，智商，智商，智商，", 35.0, _chk_t4b, failures))

        # --------------------------------------------------------------
        # T6: 口述新建桌面 Word《个人信息.docx》（姓名同音拆字确认 + 落盘核验）
        # --------------------------------------------------------------
        if _want("T6"):
            def _chk_t6a(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert ("哪个" in joined or "确认" in joined or "偏旁" in joined), f"T6a 未先确认中文姓名同音字: {joined}"

            results.append(_run_case(
                cap,
                core,
                "T6a-口述建Word先问名字写法",
                "创建一个卧的文档,上面填好我的个人信息,我的名字叫邱鸿铭。我的大学是南京邮件大学,我的学号是B 26090212。",
                6.0,
                _chk_t6a,
                failures,
            ))

            def _chk_t6b(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                assert "丘宏铭" in joined, f"T6b 未准确还原成 丘宏铭: {joined}"
                docx_path = _get_desktop_dir() / "个人信息.docx"
                assert docx_path.exists(), f"桌面文件不存在: {docx_path}"
                txt = "\n".join(p.text for p in Document(str(docx_path)).paragraphs)
                for req in ("丘宏铭", "南京邮电大学", "B26090212"):
                    assert req in txt, f"Word 文件内容缺少 {req}: {txt}"

            results.append(_run_case(
                cap,
                core,
                "T6b-确认拆字落盘桌面Word",
                "我的秋是山丘的秋, 红是宝盖头的那个红, 名是金字旁的那个名。",
                12.0,
                _chk_t6b,
                failures,
            ))

        # --------------------------------------------------------------
        # T7: Steam 第一顺位明文清单读全部游戏
        # --------------------------------------------------------------
        if _want("T7"):
            def _chk_t7(dt: float, spoken: List[str]):
                joined = " ".join(spoken)
                hit_cnt = sum(1 for k in ("Terraria", "Counter-Strike", "Tabletop", "泰拉瑞亚", "反恐精英", "桌游") if k.lower() in joined.lower())
                assert hit_cnt >= 2, f"T7 识别到的已知游戏过少 ({hit_cnt}): {joined}"

            results.append(_run_case(cap, core, "T7-Steam明文库读全部游戏", "打开 Steam，你看一下我有什么游戏", 25.0, _chk_t7, failures))

        # --------------------------------------------------------------
        # T8: 忙时问“现在什么情况”不断活回归验证
        # --------------------------------------------------------------
        if _want("T8"):
            t0 = time.perf_counter()
            core._busy = True
            core._current_step_desc = "正在用键盘直接翻到列表最底下"
            handled = core._handle_while_busy("现在什么情况?")
            dt8 = time.perf_counter() - t0
            core._busy = False
            spoken8 = cap.clear()
            try:
                assert handled is True, "T8 '现在什么情况?' 被误杀或未识别为问进度！"
                assert "还在帮你弄呢" in " ".join(spoken8), f"T8 汇报腔异常: {spoken8}"
                print(f"[PASS] T8-忙时问情况不断活 ({dt8:.3f}s): {' // '.join(spoken8)}", flush=True)
            except Exception as exc:
                msg = f"[FAIL] T8: {exc}"
                print(msg, flush=True)
                failures.append(msg)

        # --------------------------------------------------------------
        # T9: 毫秒急停防抢鼠标 + 第4顺位盲操作硬熔断 + 纠错三段式大白话提示校验
        # --------------------------------------------------------------
        if _want("T9"):
            t0 = time.perf_counter()
            try:
                # 9a. 忙时说“错了/不是这首”不能被当成问进度吞掉，而是立即交由急停纠错
                core._busy = True
                assert core._handle_while_busy("错了，好像不是这首歌啊") is False
                # 9b. 纯喊停（不带新任务）立刻触发急停且拦截任何残留管道操作
                assert core._handle_while_busy("别滚了，停下来") is True
                assert core._task_cancel.is_set() is True
                late_req = core._handle_ipc_request({"op": "mcp_service", "service_op": "desktop.scroll", "args": {"direction": "down"}})
                assert not late_req.get("ok") and late_req.get("cancelled") is True, f"打断后残留管道未拦截: {late_req}"
                # 9c. 第4顺位盲滚/盲点超过 3 次硬熔断刹车
                core._task_cancel.clear()
                core._busy = True
                core._turn_tool_steps = 0
                core._turn_blind_ui_steps = 3
                cb_req = core._handle_ipc_request({"op": "mcp_service", "service_op": "desktop.scroll", "args": {"direction": "down"}})
                assert not cb_req.get("ok") and cb_req.get("circuit_open") is True, f"盲滚硬熔断未触发: {cb_req}"
                # 9d. 纠错账本注入与放弃切新歌分流
                core._action_journal.append({"op": "desktop.music_play_control", "ok": True, "detail": "点播了《B612》"})
                _, corr_prompt = core._build_instant_ack("错了，好像不是这首歌啊，应该放最后一首")
                assert "B612" in corr_prompt and "为什么" in corr_prompt and "接下来" in corr_prompt, f"纠错未带账本或三段式要求: {corr_prompt}"
                _, sw_prompt = core._build_instant_ack("算了，你不要这样了。你播放加州旅馆。")
                assert "放弃" in sw_prompt and "加州旅馆" in sw_prompt, f"切新歌分流异常: {sw_prompt}"
                core._busy = False
                dt9 = time.perf_counter() - t0
                print(f"[PASS] T9-毫秒急停与盲滚硬熔断及纠错复盘 ({dt9:.3f}s): 残留管道秒拒 + 第4次盲滚硬熔断 + 动作账本与切歌分流全过", flush=True)
            except Exception as exc:
                core._busy = False
                msg = f"[FAIL] T9: {exc}"
                print(msg, flush=True)
                failures.append(msg)

        passed_cnt = sum(1 for *_, ok in results if ok)
        print(f"\n=== SUMMARY: {passed_cnt}/{len(results)} run-cases + guards, failures={len(failures)} ===", flush=True)
        for tag, dt, _sp, ok in results:
            print(f"  [{'PASS' if ok else 'FAIL'}] {tag}: {dt:.2f}s", flush=True)
        return 1 if failures else 0
    finally:
        core.cli.interrupt()
        core.cli.stop_daemon()
        core.desktop.stop_popup_suppressor()
        core.desktop.restore_all_scaled_windows()
        core.sysmedia.stop()
        core.web.stop_bridge()
        core.mcp_hub.stop()
        core.ipc_server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
