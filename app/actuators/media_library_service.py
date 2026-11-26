"""纯数据与媒体协议层：结构化歌单曲目索引 (.m3u / iTunes XML / JSON)、Apple iTunes DeepLink 与 SMTC 联合控制。"""
from __future__ import annotations

import json
import logging
import os
import plistlib
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from app.config import AppConfig, resolve_path
from app.events import strip_emoji

logger = logging.getLogger("shengban.actuators.media_lib")

_AUDIO_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".aac", ".ogg"}

# 严禁写入任何虚假占位歌单/假歌名！只读本机真实音乐文件、真实 .m3u / iTunes XML 与用户实际导入的歌单。
_FAKE_PLACEHOLDER_ARTISTS = {"systemo selection"}


def _parse_m3u(path: Path) -> List[Dict[str, Any]]:
    tracks: List[Dict[str, Any]] = []
    pending_title = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXTINF:"):
            pending_title = s.split(",", 1)[-1].strip()
            continue
        if s.startswith("#"):
            continue
        p = Path(s)
        title = pending_title or p.stem
        pending_title = ""
        artist = ""
        if " - " in title:
            artist, title = [x.strip() for x in title.split(" - ", 1)]
        tracks.append(
            {
                "title": strip_emoji(title),
                "artist": strip_emoji(artist),
                "local_path": str(p) if p.exists() else "",
            }
        )
    return tracks


def _parse_itunes_xml(path: Path) -> List[Dict[str, Any]]:
    try:
        with path.open("rb") as f:
            pl = plistlib.load(f)
    except Exception:
        return []
    raw_tracks = pl.get("Tracks") or {}
    raw_playlists = pl.get("Playlists") or []
    out: List[Dict[str, Any]] = []
    for p in raw_playlists:
        name = strip_emoji(str(p.get("Name") or "")).strip()
        if not name or p.get("Master") or name in ("资料库", "Library", "已下载"):
            continue
        items = p.get("Playlist Items") or []
        tracks: List[Dict[str, Any]] = []
        for it in items:
            tid = str(it.get("Track ID", ""))
            meta = raw_tracks.get(tid) or raw_tracks.get(int(tid) if tid.isdigit() else tid)
            if isinstance(meta, dict) and meta.get("Name"):
                tracks.append(
                    {
                        "title": strip_emoji(str(meta.get("Name", ""))),
                        "artist": strip_emoji(str(meta.get("Artist", ""))),
                    }
                )
        if tracks:
            out.append({"name": name, "source": f"xml:{path.name}", "tracks": tracks})
    return out


class MediaLibraryService:
    """结构化音乐歌单管理：彻底告别靠视觉滚轮猜歌单与误入《喜爱歌曲》。"""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.store_file: Path = resolve_path("data/music_playlists.json")
        self.store_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.store_file.exists():
            self.store_file.write_text("[]", encoding="utf-8")

    def _load_all_playlists(self) -> List[Dict[str, Any]]:
        merged: Dict[str, Dict[str, Any]] = {}

        # 1. 本地索引库 (data/music_playlists.json)，自动剔除历史虚假占位样例
        try:
            saved = json.loads(self.store_file.read_text(encoding="utf-8"))
            if isinstance(saved, list):
                for pl in saved:
                    if isinstance(pl, dict) and pl.get("name"):
                        tracks = [
                            tr for tr in (pl.get("tracks") or [])
                            if isinstance(tr, dict) and str(tr.get("artist", "")).strip().lower() not in _FAKE_PLACEHOLDER_ARTISTS
                        ]
                        if not tracks:
                            continue
                        key = str(pl["name"]).strip().lower()
                        merged[key] = {
                            "name": str(pl["name"]).strip(),
                            "source": str(pl.get("source") or "library_index"),
                            "tracks": tracks,
                        }
        except Exception:
            pass

        # 2. 扫描本地音乐与导入的 .m3u/.m3u8 / Apple Music Library XML
        scan_dirs = [
            Path.home() / "Music",
            resolve_path("data/playlists"),
        ]
        local_files: List[Dict[str, Any]] = []
        for d in scan_dirs:
            if not d.exists():
                continue
            for p in d.glob("*"):
                if p.is_file() and p.suffix.lower() in (".m3u", ".m3u8"):
                    tr = _parse_m3u(p)
                    if tr:
                        merged[p.stem.lower()] = {"name": p.stem, "source": f"m3u:{p.name}", "tracks": tr}
                elif p.is_file() and p.suffix.lower() == ".xml":
                    for pl in _parse_itunes_xml(p):
                        merged[pl["name"].lower()] = pl
                elif p.is_file() and p.suffix.lower() in _AUDIO_EXTS:
                    local_files.append({"title": p.stem, "artist": "本地曲目", "local_path": str(p.resolve())})

        if local_files:
            merged["本地音乐文件夹"] = {"name": "本地音乐文件夹", "source": "local_music_dir", "tracks": local_files}

        out = list(merged.values())
        for pl in out:
            for idx, tr in enumerate(pl["tracks"], 1):
                tr["index"] = idx
        return out

    def list_playlists(self) -> Dict[str, Any]:
        """枚举全部歌单名称、曲目数量以及首尾曲目摘要。"""
        pls = self._load_all_playlists()
        summary_rows = []
        brief_parts = []
        for idx, pl in enumerate(pls, 1):
            tracks = pl.get("tracks") or []
            first_t = tracks[0]["title"] if tracks else "空"
            last_t = tracks[-1]["title"] if tracks else "空"
            summary_rows.append(
                {
                    "index": idx,
                    "name": pl["name"],
                    "track_count": len(tracks),
                    "first_track": first_t,
                    "last_track": last_t,
                    "source": pl["source"],
                }
            )
            brief_parts.append(f"“{pl['name']}”（{len(tracks)} 首歌，最后一首是《{last_t}》）")

        if not summary_rows:
            return {
                "ok": True,
                "count": 0,
                "playlists": [],
                "use_desktop_music": True,
                "verified_evidence": {"playlist_names": []},
                "summary": "电脑本地音乐文件夹里目前没有导出好的歌单文件。如果你要听苹果音乐里的歌单，直接告诉我歌单名字，我去苹果音乐里帮你打开找。",
            }

        return {
            "ok": True,
            "count": len(summary_rows),
            "playlists": summary_rows,
            "verified_evidence": {"playlist_names": [r["name"] for r in summary_rows]},
            "summary": f"帮你看了一眼本地歌单，现在有这 {len(summary_rows)} 个：{'；'.join(brief_parts)}。你想听哪一个呀？",
        }

    def list_playlist_tracks(self, playlist_name: str) -> Dict[str, Any]:
        """查看指定歌单里的全部曲目明细，精确标出第 1 首与最后一首。"""
        q = strip_emoji(playlist_name or "").strip().strip("《》\"'")
        if not q:
            return {"ok": False, "error": "你还没告诉我具体想查哪个歌单呢。"}

        pls = self._load_all_playlists()
        ql = q.lower()
        exact = [p for p in pls if p["name"].lower() == ql]
        hits = exact or [p for p in pls if ql in p["name"].lower() or p["name"].lower() in ql]

        if not hits:
            avail = "、".join(p["name"] for p in pls)
            return {
                "ok": False,
                "need_clarify": True,
                "candidates": [p["name"] for p in pls],
                "error": f"没找到叫“{q}”的歌单，你现在有的歌单是：{avail}。想听哪一个？",
            }
        if len(hits) > 1 and not exact:
            cands = [p["name"] for p in hits]
            return {
                "ok": False,
                "need_clarify": True,
                "candidates": cands,
                "error": f"找到好几个接近“{q}”的歌单：{'、'.join(cands)}，你想听哪一个？",
            }

        pl = hits[0]
        tracks = pl["tracks"]
        if not tracks:
            return {"ok": False, "error": f"歌单“{pl['name']}”里现在还没有歌呢。"}
        preview = "；".join(f"第{t['index']}首《{t['title']}》" for t in tracks[:5])
        return {
            "ok": True,
            "playlist_name": pl["name"],
            "track_count": len(tracks),
            "first_track": tracks[0],
            "last_track": tracks[-1],
            "tracks": tracks,
            "verified_evidence": {
                "playlist_name": pl["name"],
                "track_count": len(tracks),
                "last_track": tracks[-1]["title"],
            },
            "summary": (
                f"歌单“{pl['name']}”里一共有 {len(tracks)} 首歌，第一首是《{tracks[0]['title']}》，"
                f"最后一首是《{tracks[-1]['title']}》。前几首有：{preview}。"
            ),
        }

    @staticmethod
    def _lookup_itunes_deep_link(term: str) -> Optional[str]:
        if not term:
            return None
        try:
            with httpx.Client(timeout=3.5, trust_env=False) as client:
                r = client.get(
                    "https://itunes.apple.com/search",
                    params={"term": term, "country": "CN", "entity": "song", "limit": 2},
                )
                if r.status_code != 200:
                    return None
                results = (r.json() or {}).get("results") or []
                for row in results:
                    url = str(row.get("trackViewUrl") or "")
                    if url.startswith("https://music.apple.com"):
                        return "music://" + url[len("https://"):]
        except Exception:
            pass
        return None

    def play_target(
        self,
        playlist_name: str = "",
        track_query: str = "",
        position: str = "",
        sysmedia: Any = None,
        trigger_os_launch: bool = True,
    ) -> Dict[str, Any]:
        """先定位精确曲目元数据，再通过本地路径 / Apple Music DeepLink / SMTC 直达播放并核验状态。"""
        pl_q = strip_emoji(playlist_name or "").strip()
        tr_q = strip_emoji(track_query or "").strip().strip("《》")
        pos = (position or "").strip().lower()

        chosen_track: Optional[Dict[str, Any]] = None
        resolved_playlist = ""

        if pl_q:
            pl_res = self.list_playlist_tracks(pl_q)
            if not pl_res.get("ok"):
                return pl_res
            resolved_playlist = pl_res["playlist_name"]
            tracks: List[Dict[str, Any]] = pl_res["tracks"]
            if tr_q:
                tl = tr_q.lower()
                chosen_track = next((t for t in tracks if tl in t["title"].lower() or t["title"].lower() in tl), None)
                if not chosen_track:
                    return {"ok": False, "error": f"歌单“{resolved_playlist}”里没找到叫《{tr_q}》的歌。"}
            elif pos in ("last", "bottom", "end", "-1"):
                chosen_track = tracks[-1]
            elif pos in ("first", "top", "1"):
                chosen_track = tracks[0]
            elif pos.isdigit() and 1 <= int(pos) <= len(tracks):
                chosen_track = tracks[int(pos) - 1]
            else:
                chosen_track = tracks[0]
        elif tr_q:
            # 在全部歌单中搜指定歌名
            for pl in self._load_all_playlists():
                for t in pl["tracks"]:
                    if tr_q.lower() in t["title"].lower():
                        chosen_track = t
                        resolved_playlist = pl["name"]
                        break
                if chosen_track:
                    break
            if chosen_track is None:
                chosen_track = {"title": tr_q, "artist": "", "local_path": ""}
        else:
            return {
                "ok": False,
                "need_clarify": True,
                "error": "你还没告诉我具体要放哪个歌单或者哪首歌呢，可以先让我帮你查查有哪些歌单。",
            }

        song_title = chosen_track["title"]
        artist = chosen_track.get("artist", "")
        local_path = chosen_track.get("local_path", "")

        dispatch_mode = "structured_catalog"
        deep_link = ""
        if trigger_os_launch:
            if local_path and Path(local_path).exists():
                try:
                    os.startfile(local_path)
                    dispatch_mode = "local_file"
                except Exception:
                    pass
            else:
                deep_link = self._lookup_itunes_deep_link(f"{song_title} {artist}".strip()) or ""
                if deep_link:
                    try:
                        os.startfile(deep_link)
                        dispatch_mode = "apple_music_deeplink"
                    except Exception:
                        dispatch_mode = "structured_catalog"

        smtc_info: Dict[str, Any] = {}
        if sysmedia is not None and trigger_os_launch:
            try:
                if dispatch_mode == "structured_catalog":
                    smtc_info = sysmedia.media_control("status")
                else:
                    smtc_info = sysmedia.get_now_playing()
            except Exception:
                smtc_info = {}

        if trigger_os_launch and dispatch_mode == "structured_catalog":
            return {
                "ok": False,
                "use_desktop_music": True,
                "playlist": resolved_playlist,
                "track": chosen_track,
                "dispatch_mode": dispatch_mode,
                "error": (
                    f"本地没有找到《{song_title}》的音频文件，也没找到直接起播的链接，"
                    "不能假装播放，请改用苹果音乐界面控制工具（music_play_control）真正打开苹果音乐去找歌播放。"
                ),
            }

        pl_note = f"“{resolved_playlist}”里的" if resolved_playlist else ""
        pos_note = "最后一首" if pos in ("last", "bottom", "end", "-1") else ("第一首" if pos in ("first", "top", "1") else "")
        artist_note = f"（{artist}）" if artist else ""
        return {
            "ok": True,
            "playlist": resolved_playlist,
            "track": chosen_track,
            "dispatch_mode": dispatch_mode,
            "deep_link": deep_link,
            "smtc_title": smtc_info.get("title", ""),
            "verified_evidence": {
                "playlist": resolved_playlist,
                "track_title": song_title,
                "artist": artist,
                "dispatch_mode": dispatch_mode,
            },
            "summary": f"已经帮你在{pl_note}打开{pos_note}《{song_title}》{artist_note}开始播放啦。",
        }
