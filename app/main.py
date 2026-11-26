"""声伴 (Shengban) 本地便携主程序启动入口。

用法：
  python -m app.main              # 正常启动（空格按住说话 + 底部演示监控浮条）
  python -m app.main --headless   # 纯无界面后台盲操模式（不显示监控浮条）
  python -m app.main --demo-buzz  # 启动后自动试听全部 6 种嗡嗡震动音
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.config import load_config, resolve_path
from app.core import ShengbanCore


def _setup_logging(level_name: str) -> None:
    log_dir = resolve_path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "shengban.log"
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="声伴：本地便携视障电脑助手（测试版）")
    parser.add_argument("--headless", action="store_true", help="纯后台无界面盲操运行")
    parser.add_argument("--mode", choices=["a", "b"], default=None, help="覆盖空格触发模式（b=0延迟接管, a=长按切换）")
    parser.add_argument("--demo-buzz", action="store_true", help="启动后演示全部 6 种拟真嗡嗡声与立体声")
    parser.add_argument("--config", default=None, help="自定义 config.yaml 路径")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.mode:
        cfg.raw.setdefault("input", {})["mode"] = args.mode
    _setup_logging(str(cfg.get("app.log_level", "INFO")))

    core = ShengbanCore(cfg)
    show_hud = (not args.headless) and bool(cfg.get("app.show_hud_on_start", True))

    def _handle_sig(_sig, _frame):
        core.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_sig)

    print("=" * 64)
    print("  声伴 (Shengban) 本地便携视障电脑助手 · 测试版")
    print(f"  大脑状态  : {core.cli.status_label()}")
    print(f"  空格模式  : 方案 {core.hotkeys.mode.upper()}（按住空格说话，松手即发；Ctrl+Alt+S 暂停/恢复）")
    print("  常用热键  : Esc=打断/取消 | 双击Esc=撤回快照 | Enter=敏感双震放行")
    print("             Alt+↑/↓=重听段落 | Ctrl+↑/↓=语速 | Ctrl+Shift+H=脱敏截图")
    print("             Ctrl+Alt+H=显隐监控浮条")
    print("=" * 64)

    core.start(enable_hotkeys=True, announce=True)
    if args.demo_buzz:
        core.demo_haptic_showcase()

    try:
        if show_hud:
            from app.ui.monitor_hud import MonitorHUD
            hud = MonitorHUD(core)
            hud.run_blocking()
        else:
            while True:
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        core.stop()


if __name__ == "__main__":
    main()
