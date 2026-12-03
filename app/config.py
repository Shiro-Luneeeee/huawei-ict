"""统一配置与路径加载模块（支持便携相对路径与 .env 华为云凭证注入）。"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

import yaml
from dotenv import load_dotenv

APP_ROOT = Path(__file__).resolve().parent.parent
PIPE_NAME = r"\\.\pipe\shengban_local_ipc"


def resolve_path(rel_or_abs: str | Path) -> Path:
    p = Path(rel_or_abs)
    if p.is_absolute():
        return p
    return (APP_ROOT / p).resolve()


@dataclass
class AppConfig:
    raw: Dict[str, Any] = field(default_factory=dict)

    # Huawei Cloud / CodeArts Credentials (from env / .env)
    codearts_ak: str = ""
    codearts_sk: str = ""
    huawei_ak: str = ""
    huawei_sk: str = ""
    huawei_region: str = "cn-north-4"
    huawei_project_id: str = ""

    def get(self, dotted_key: str, default: Any = None) -> Any:
        cur: Any = self.raw
        for part in dotted_key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    @property
    def has_codearts_auth(self) -> bool:
        return bool(self.codearts_ak.strip() and self.codearts_sk.strip())

    @property
    def has_huawei_cloud_auth(self) -> bool:
        return bool(
            self.huawei_ak.strip()
            and self.huawei_sk.strip()
            and self.huawei_project_id.strip()
        )

    @property
    def sensitive_keywords(self) -> List[str]:
        return list(self.get("safety.sensitive_keywords", []))

    def find_codearts_exe(self) -> str | None:
        cfg_exe = str(self.get("brain.codearts_exe", "") or "").strip()
        if cfg_exe and Path(cfg_exe).exists():
            return str(Path(cfg_exe).resolve())

        candidates = [
            APP_ROOT / ".local-tools" / "codearts" / "bin" / "codearts.exe",  # D 盘项目本地安装
            APP_ROOT / "bin" / "codearts.exe",  # 未来 U 盘随身内置目录
            Path.home() / ".codeartsdoer" / "installers" / "bin" / "codearts.exe",
            Path.home() / ".codeartsdoer" / "installers" / "codearts.cmd",
        ]
        for cand in candidates:
            if cand.exists():
                return str(cand.resolve())

        found = shutil.which("codearts") or shutil.which("codearts.exe")
        return found


def load_config(config_path: str | Path | None = None) -> AppConfig:
    env_file = APP_ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)

    cfg_file = Path(config_path) if config_path else (APP_ROOT / "config.yaml")
    data: Dict[str, Any] = {}
    if cfg_file.exists():
        with cfg_file.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    cfg = AppConfig(
        raw=data,
        codearts_ak=os.environ.get("CODEARTS_CLI_AK", ""),
        codearts_sk=os.environ.get("CODEARTS_CLI_SK", ""),
        huawei_ak=os.environ.get("HUAWEI_CLOUD_AK", "") or os.environ.get("CODEARTS_CLI_AK", ""),
        huawei_sk=os.environ.get("HUAWEI_CLOUD_SK", "") or os.environ.get("CODEARTS_CLI_SK", ""),
        huawei_region=os.environ.get("HUAWEI_CLOUD_REGION", "cn-north-4"),
        huawei_project_id=os.environ.get("HUAWEI_CLOUD_PROJECT_ID", ""),
    )

    # Ensure key runtime directories exist
    for rel_dir in (
        cfg.get("safety.snapshot_dir", "data/snapshots"),
        cfg.get("safety.help_export_dir", "data/help_exports"),
        cfg.get("desktop.demo_workspace", "demo_files"),
        "logs",
    ):
        resolve_path(rel_dir).mkdir(parents=True, exist_ok=True)

    return cfg
