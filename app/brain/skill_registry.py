"""标准 SKILL.md 注册表与动态匹配/OpenCode 镜像同步器。"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional

from app.config import APP_ROOT

logger = logging.getLogger("shengban.brain.skills")


@dataclass
class SkillSpec:
    name: str
    description: str
    mcp_servers: List[str] = field(default_factory=list)
    inspect_tools: List[str] = field(default_factory=list)
    act_tools: List[str] = field(default_factory=list)
    keywords: List[str] = field(default_factory=list)
    priority: int = 10
    instructions: str = ""
    path: str = ""


def _parse_skill_md(path: Path) -> Optional[SkillSpec]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    m = re.match(r"^\s*---\s*\r?\n(.*?)\r?\n---\s*\r?\n(.*)$", raw, re.DOTALL)
    if not m:
        return None
    fm_text, body = m.group(1), m.group(2).strip()

    meta: Dict[str, object] = {}
    cur_list_key: Optional[str] = None
    for line in fm_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and cur_list_key is not None:
            lst = meta.setdefault(cur_list_key, [])
            if isinstance(lst, list):
                lst.append(stripped[2:].strip().strip("\"'"))
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip().strip("\"'")
            if not v:
                cur_list_key = k
                meta[k] = []
            else:
                cur_list_key = None
                meta[k] = v

    name = str(meta.get("name") or path.parent.name).strip()
    desc = str(meta.get("description") or "").strip()
    try:
        prio = int(str(meta.get("priority") or 10))
    except ValueError:
        prio = 10

    def _as_list(key: str) -> List[str]:
        val = meta.get(key)
        return [str(x) for x in val] if isinstance(val, list) else []

    return SkillSpec(
        name=name,
        description=desc,
        mcp_servers=_as_list("mcp_servers"),
        inspect_tools=_as_list("inspect_tools"),
        act_tools=_as_list("act_tools"),
        keywords=_as_list("keywords"),
        priority=prio,
        instructions=body,
        path=str(path.resolve()),
    )


class SkillRegistry:
    """加载 skills/*/SKILL.md 领域行动规程并同步至 .opencode/skills 与 scripts/.opencode/skills。"""

    def __init__(self, skills_dir: Optional[Path] = None) -> None:
        self.skills_dir = skills_dir or (APP_ROOT / "skills")
        self._skills: Dict[str, SkillSpec] = {}
        self.reload()

    def reload(self) -> None:
        loaded: Dict[str, SkillSpec] = {}
        if self.skills_dir.exists():
            for md in sorted(self.skills_dir.glob("*/SKILL.md")):
                spec = _parse_skill_md(md)
                if spec:
                    loaded[spec.name] = spec
        self._skills = loaded
        self.sync_to_opencode_dirs()

    def sync_to_opencode_dirs(self) -> None:
        """把真实可执行的领域 SKILL.md 同步镜像给华为云 CodeArts CLI 读取。"""
        if not self.skills_dir.exists():
            return
        targets = [
            APP_ROOT / ".opencode" / "skills",
            APP_ROOT / "scripts" / ".opencode" / "skills",
        ]
        for dst_root in targets:
            if not dst_root.parent.exists():
                try:
                    dst_root.parent.mkdir(parents=True, exist_ok=True)
                except Exception:
                    continue
            try:
                dst_root.mkdir(parents=True, exist_ok=True)
                for skill_dir in self.skills_dir.iterdir():
                    if not skill_dir.is_dir() or not (skill_dir / "SKILL.md").exists():
                        continue
                    target_dir = dst_root / skill_dir.name
                    target_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(skill_dir / "SKILL.md", target_dir / "SKILL.md")
            except Exception as exc:
                logger.debug("同步 SKILL.md 到 %s 失败: %s", dst_root, exc)

    def get(self, name: str) -> Optional[SkillSpec]:
        return self._skills.get(name)

    def list_all(self) -> List[SkillSpec]:
        return list(self._skills.values())

    def match_skill(self, utterance: str, last_skill: Optional[str] = None) -> Optional[SkillSpec]:
        """根据口语关键词匹配最精准的唯一领域 Skill（用于工具视野白名单裁剪与 SOP 挂载）。"""
        text = (utterance or "").strip().lower()
        if not text:
            return self._skills.get(last_skill) if last_skill else None

        best: Optional[tuple[int, SkillSpec]] = None
        for spec in self._skills.values():
            hits = sum(len(kw) + 4 for kw in spec.keywords if kw.lower() in text)
            if hits > 0:
                score = hits * 10 + spec.priority
                if best is None or score > best[0]:
                    best = (score, spec)
        if best is not None:
            return best[1]
        if last_skill and last_skill in self._skills:
            return self._skills[last_skill]
        return None
