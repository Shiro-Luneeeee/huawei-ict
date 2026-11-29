"""纯数据与系统协议层：Steam 明文清单 (.vdf/.acf) 秒读、游戏协议启动与本机应用/窗口管理（零 GUI 截图点击）。"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import win32con
import win32gui
import win32process

from app.events import strip_emoji
from app.safety.confirm_gate import ConfirmGate

logger = logging.getLogger("shengban.actuators.steam_app")

_APP_ALIASES: Dict[str, List[str]] = {
    "微信": ["wechat", "weixin", "微信"],
    "苹果音乐": ["apple music", "applemusic", "itunes", "音乐"],
    "谷歌浏览器": ["google chrome", "chrome"],
    "steam": ["steam"],
    "记事本": ["notepad", "记事本"],
    "计算器": ["calculator", "calc", "计算器"],
    "网易云音乐": ["cloudmusic", "netease", "网易云"],
    "飞书": ["feishu", "lark", "飞书"],
    "钉钉": ["dingtalk", "钉钉"],
}

_PROTECTED_PROCESS_TITLES = ("声伴", "explorer", "taskmgr", "antigravity", "powershell", "cmd")


def _extract_vdf_strings(raw_text: str, key: str) -> List[str]:
    pat = re.compile(rf'"{re.escape(key)}"\s+"([^"]+)"', re.IGNORECASE)
    return [m.group(1).replace("\\\\", "\\") for m in pat.finditer(raw_text)]


def _parse_acf_kv(raw_text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for m in re.finditer(r'"([A-Za-z0-9_]+)"\s+"([^"]*)"', raw_text):
        out[m.group(1).lower()] = m.group(2)
    return out


class SteamAndAppService:
    """用明文清单、开始菜单快捷方式、系统 URI 协议与窗口句柄管控游戏及桌面应用。"""

    def __init__(self, confirm_gate: Optional[ConfirmGate] = None) -> None:
        self.confirm = confirm_gate

    @staticmethod
    def _discover_steam_roots() -> List[Path]:
        roots: List[Path] = []
        seen = set()

        def _add(p: Optional[Path]) -> None:
            if not p:
                return
            try:
                if p.exists() and p.is_dir():
                    key = str(p.resolve()).lower()
                    if key not in seen:
                        seen.add(key)
                        roots.append(p.resolve())
            except Exception:
                pass

        # 1. 注册表探测 Steam 安装目录
        try:
            import winreg

            for hkey, sub, val in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(hkey, sub) as k:
                        raw, _ = winreg.QueryValueEx(k, val)
                        if raw:
                            _add(Path(str(raw)))
                except Exception:
                    continue
        except Exception:
            pass

        # 2. 常见磁盘路径保底
        for cand in (
            r"C:\Program Files (x86)\Steam",
            r"C:\Program Files\Steam",
            r"C:\Steam",
            r"D:\Steam",
            r"D:\SteamLibrary",
            r"E:\Steam",
            r"E:\SteamLibrary",
            r"F:\SteamLibrary",
        ):
            _add(Path(cand))

        # 3. 解析 libraryfolders.vdf 发现跨盘 Steam 库
        for root in list(roots):
            vdf = root / "steamapps" / "libraryfolders.vdf"
            if vdf.exists():
                try:
                    txt = vdf.read_text(encoding="utf-8", errors="ignore")
                    for lib_path in _extract_vdf_strings(txt, "path"):
                        _add(Path(lib_path))
                except Exception:
                    pass
        return roots

    def list_steam_games(self) -> Dict[str, Any]:
        """<20ms 毫秒级解析所有磁盘 libraryfolders.vdf 与 appmanifest_*.acf 明文游戏清单。"""
        steam_roots = self._discover_steam_roots()
        steamapps_dirs: List[str] = []
        games: List[Dict[str, Any]] = []
        seen_appids = set()

        for root in steam_roots:
            sa = root / "steamapps"
            if not sa.exists():
                continue
            steamapps_dirs.append(str(sa))
            for acf in sorted(sa.glob("appmanifest_*.acf")):
                try:
                    kv = _parse_acf_kv(acf.read_text(encoding="utf-8", errors="ignore"))
                except Exception:
                    continue
                appid = str(kv.get("appid") or "").strip()
                name = strip_emoji(str(kv.get("name") or "")).strip()
                if not appid or not name:
                    continue
                # 排除公共运行库组件
                if appid == "228980" or "common redistributables" in name.lower():
                    continue
                if appid in seen_appids:
                    continue
                seen_appids.add(appid)
                size_bytes = int(kv.get("sizeondisk") or 0) if str(kv.get("sizeondisk") or "").isdigit() else 0
                games.append(
                    {
                        "index": len(games) + 1,
                        "appid": appid,
                        "name": name,
                        "size_gb": round(size_bytes / (1024 ** 3), 2) if size_bytes > 0 else 0.0,
                        "library_path": str(sa),
                    }
                )

        if not steamapps_dirs:
            return {
                "ok": False,
                "games": [],
                "error": "我找了一圈常用磁盘路径，没在这台电脑上找到 Steam 的游戏库目录。",
            }

        if not games:
            return {
                "ok": True,
                "count": 0,
                "games": [],
                "verified_evidence": {"source": "steam_acf_manifest", "count": 0, "steamapps_dirs": steamapps_dirs},
                "summary": "看了 Steam 游戏清单，目前里面还没有已经安装好的游戏。",
            }

        for idx, g in enumerate(games, 1):
            g["index"] = idx

        names = [g["name"] for g in games]
        brief = "、".join(names[:8])
        more = f"等一共 {len(names)} 款游戏" if len(names) > 8 else f"，一共 {len(names)} 款"
        return {
            "ok": True,
            "count": len(games),
            "games": games,
            "verified_evidence": {
                "source": "steam_acf_manifest",
                "count": len(games),
                "steamapps_dirs": steamapps_dirs,
            },
            "summary": f"帮你翻了 Steam 游戏清单，已经装好的游戏有：{brief}{more}。想打开哪一款直接跟我说名字就行。",
        }

    def launch_steam_game(self, appid_or_name: str, launch_protocol: bool = True) -> Dict[str, Any]:
        """严格基于已安装清单解析 appid，再通过 steam://rungameid/<appid> 系统协议一键启动。"""
        q = strip_emoji(appid_or_name or "").strip()
        if not q:
            return {"ok": False, "error": "你还没告诉我想打开哪一款游戏呢。"}

        listing = self.list_steam_games()
        if not listing.get("ok"):
            return listing
        games: List[Dict[str, Any]] = listing.get("games") or []
        if not games:
            return {"ok": False, "error": "Steam 里现在还没有检测到已安装的游戏，没法直接启动。"}

        ql = q.lower()
        exact = [g for g in games if g["appid"] == q or g["name"].lower() == ql]
        hits = exact or [g for g in games if ql in g["name"].lower() or g["name"].lower() in ql]

        if not hits:
            sample = "、".join(g["name"] for g in games[:6])
            return {
                "ok": False,
                "need_clarify": True,
                "candidates": games,
                "error": f"已安装的游戏里没找到“{q}”，现在库里有：{sample}。你想开哪一款？",
            }
        if len(hits) > 1 and not exact:
            sample = "、".join(g["name"] for g in hits[:5])
            return {
                "ok": False,
                "need_clarify": True,
                "candidates": hits,
                "error": f"名字跟“{q}”相关的游戏有好几款：{sample}，你想打开哪一款？",
            }

        target = hits[0]
        uri = f"steam://rungameid/{target['appid']}"
        if launch_protocol:
            try:
                os.startfile(uri)
            except Exception as exc:
                return {"ok": False, "error": f"调起 Steam 启动游戏《{target['name']}》时出错了：{exc}"}

        return {
            "ok": True,
            "game": target,
            "launch_uri": uri,
            "verified_evidence": {"appid": target["appid"], "name": target["name"], "launch_uri": uri},
            "summary": f"正在通过 Steam 帮你启动《{target['name']}》，稍等几秒就会拉起画面啦。",
        }

    @staticmethod
    def _enum_visible_windows() -> List[Dict[str, Any]]:
        wins: List[Dict[str, Any]] = []

        def _cb(hwnd: int, _lparam: Any) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = strip_emoji(win32gui.GetWindowText(hwnd) or "").strip()
                if not title or len(title) <= 1:
                    return True
                if any(bad in title for bad in ("Program Manager", "Default IME", "MSCTFIME UI", "Windows 输入体验")):
                    return True
                if not win32gui.IsIconic(hwnd):
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    if (r - l) < 80 or (b - t) < 60:
                        return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                wins.append({"hwnd": hwnd, "pid": pid, "title": title, "minimized": bool(win32gui.IsIconic(hwnd))})
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
        return wins

    @staticmethod
    def _scan_start_menu_apps() -> List[Dict[str, str]]:
        dirs = []
        for env_key, sub in (
            ("PROGRAMDATA", r"Microsoft\Windows\Start Menu\Programs"),
            ("APPDATA", r"Microsoft\Windows\Start Menu\Programs"),
        ):
            base = os.environ.get(env_key, "")
            if base:
                p = Path(base) / sub
                if p.exists():
                    dirs.append(p)
        apps: List[Dict[str, str]] = []
        seen = set()
        for d in dirs:
            try:
                for item in d.rglob("*.lnk"):
                    stem = strip_emoji(item.stem).strip()
                    if not stem:
                        continue
                    key = stem.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    apps.append({"name": stem, "path": str(item.resolve())})
            except Exception:
                continue
        return apps

    def list_apps_and_windows(self, query: str = "", scope: str = "all") -> Dict[str, Any]:
        """枚举当前打开的窗口标题与开始菜单已装软件清单（纯系统 API，不截屏）。"""
        ql = strip_emoji(query or "").strip().lower()
        sc = (scope or "all").strip().lower()
        windows = self._enum_visible_windows() if sc in ("all", "windows", "running") else []
        apps = self._scan_start_menu_apps() if sc in ("all", "installed", "apps") else []

        if ql:
            aliases = _APP_ALIASES.get(ql, [])
            terms = [ql] + [a.lower() for a in aliases]
            windows = [w for w in windows if any(t in w["title"].lower() for t in terms)]
            apps = [a for a in apps if any(t in a["name"].lower() for t in terms)]

        win_titles = [w["title"] for w in windows[:6]]
        app_names = [a["name"] for a in apps[:8]]
        parts = []
        if windows:
            parts.append(f"当前开着的窗口有 {len(windows)} 个：{'、'.join(win_titles)}")
        if apps and sc != "windows":
            parts.append(f"开始菜单里匹配到的软件有 {len(apps)} 个：{'、'.join(app_names)}")
        if not parts:
            parts.append(f"暂时没有找到跟“{query}”相关的软件或窗口。" if ql else "桌面现在很干净，没有开着的软件窗口。")

        return {
            "ok": True,
            "windows": windows[:20],
            "installed_apps": apps[:30],
            "verified_evidence": {"windows_count": len(windows), "apps_count": len(apps)},
            "summary": "；".join(parts) + "。",
        }

    def launch_or_close_app(self, app_name: str = "", action: str = "launch") -> Dict[str, Any]:
        """通过系统快捷方式 / UWP 协议 / 进程与窗口消息启停软件或一键清屏。"""
        act = (action or "launch").strip().lower()
        if act in ("clear_screen", "clear", "desktop"):
            closed = 0
            for w in self._enum_visible_windows():
                if any(p in w["title"].lower() for p in _PROTECTED_PROCESS_TITLES):
                    continue
                if not w["minimized"]:
                    try:
                        win32gui.ShowWindow(w["hwnd"], win32con.SW_MINIMIZE)
                        closed += 1
                    except Exception:
                        pass
            return {
                "ok": True,
                "minimized_count": closed,
                "verified_evidence": {"minimized_count": closed},
                "summary": f"已经帮您把 {closed} 个窗口收起放到任务栏，桌面清净啦。" if closed else "桌面原本就很清爽，没有多余窗口挡着。",
            }

        target = strip_emoji(app_name or "").strip()
        if not target:
            return {"ok": False, "error": "你还没告诉我具体要打开或关掉哪个软件呢。"}

        tl = target.lower()
        search_terms = [tl] + [a.lower() for a in _APP_ALIASES.get(tl, [])]

        if act in ("close", "quit", "exit"):
            matched_wins = [
                w for w in self._enum_visible_windows()
                if any(t in w["title"].lower() for t in search_terms)
                and not any(p in w["title"].lower() for p in _PROTECTED_PROCESS_TITLES)
            ]
            if not matched_wins:
                return {
                    "ok": True,
                    "closed_count": 0,
                    "verified_evidence": {"closed_count": 0, "target": target},
                    "summary": f"看了看当前电脑，{target} 原本就没有开着呢。",
                }
            if self.confirm is not None and any(k in tl for k in ("全部", "所有")):
                ok = self.confirm.request_confirmation("close_app", f"即将关闭《{target}》", {"target": target})
                if not ok:
                    return {"ok": False, "cancelled": True, "error": f"已经取消关闭 {target}。"}
            closed = 0
            for w in matched_wins[:3]:
                try:
                    win32gui.PostMessage(w["hwnd"], win32con.WM_CLOSE, 0, 0)
                    closed += 1
                except Exception:
                    pass
            return {
                "ok": True,
                "closed_count": closed,
                "verified_evidence": {"closed_count": closed, "target": target},
                "summary": f"已经帮你把 {target} 关掉啦。",
            }

        # launch
        # 1. 先检查是否已打开，若是则置前恢复
        for w in self._enum_visible_windows():
            if any(t in w["title"].lower() for t in search_terms):
                try:
                    if win32gui.IsIconic(w["hwnd"]):
                        win32gui.ShowWindow(w["hwnd"], win32con.SW_RESTORE)
                    win32gui.SetForegroundWindow(w["hwnd"])
                except Exception:
                    pass
                return {
                    "ok": True,
                    "app_title": w["title"],
                    "verified_evidence": {"hwnd": w["hwnd"], "title": w["title"], "mode": "focused"},
                    "summary": f"刚才 {target} 已经开着了，我帮你把它切到最前面啦。",
                }

        # 2. UWP / 系统常用协议直开
        if any(k in tl for k in ("苹果音乐", "apple music")):
            try:
                os.startfile("music://")
                return {"ok": True, "verified_evidence": {"uri": "music://"}, "summary": "已经帮你打开苹果音乐啦。"}
            except Exception:
                pass
        if "steam" in tl:
            try:
                os.startfile("steam://open/main")
                return {"ok": True, "verified_evidence": {"uri": "steam://open/main"}, "summary": "已经帮你打开 Steam 啦。"}
            except Exception:
                pass

        # 3. 扫开始菜单 .lnk
        apps = self._scan_start_menu_apps()
        hit = next((a for a in apps if any(t in a["name"].lower() for t in search_terms)), None)
        if hit:
            try:
                os.startfile(hit["path"])
                return {
                    "ok": True,
                    "app_name": hit["name"],
                    "verified_evidence": {"lnk_path": hit["path"]},
                    "summary": f"已经帮你把《{hit['name']}》打开啦。",
                }
            except Exception as exc:
                return {"ok": False, "error": f"打开《{hit['name']}》的时候出了点问题：{exc}"}

        # 4. 记事本/计算器等系统命令
        for sys_kw, cmd in (("记事本", "notepad.exe"), ("notepad", "notepad.exe"), ("计算器", "calc.exe"), ("calc", "calc.exe")):
            if sys_kw in tl:
                subprocess.Popen([cmd], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                return {"ok": True, "verified_evidence": {"exe": cmd}, "summary": f"已经帮你打开{target}了。"}

        return {"ok": False, "error": f"我在开始菜单和当前窗口里没找到叫“{target}”的软件。"}
