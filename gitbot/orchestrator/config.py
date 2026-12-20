"""加载 GitBot 配置：config.yml + 环境变量（敏感项）。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "gitbot" / "config.yml"
EXAMPLE_PATH = ROOT / "gitbot" / "config.example.yml"
PROMPTS_DIR = ROOT / "gitbot" / "prompts"
TEMPLATES_DIR = ROOT / "gitbot" / "templates"
STATE_DIR = ROOT / "gitbot" / "state"
DOCS_DIR = ROOT / "gitbot" / "docs"


@dataclass
class Settings:
    base_url: str
    api_key: str
    model: str
    raw: dict[str, Any] = field(default_factory=dict)

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层必须是映射")
    return data


def load_settings() -> Settings:
    raw = _load_yaml(CONFIG_PATH) or _load_yaml(EXAMPLE_PATH)

    base_url = os.environ.get("GITBOT_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("GITBOT_API_KEY", "")
    model = os.environ.get("GITBOT_MODEL", "")

    if not base_url:
        raise SystemExit(
            "缺少 GITBOT_BASE_URL。请到仓库 Settings → Secrets and variables → Actions "
            "添加 GITBOT_BASE_URL（OpenAI 兼容接口地址，如 https://api.openai.com/v1）。"
        )
    if not api_key:
        raise SystemExit(
            "缺少 GITBOT_API_KEY。请到仓库 Settings → Secrets and variables → Actions "
            "添加 GITBOT_API_KEY。"
        )
    if not model:
        model = raw.get("model", "") or "deepseek-flash"
        os.environ.setdefault("GITBOT_MODEL", model)

    return Settings(base_url=base_url, api_key=api_key, model=model, raw=raw)


def ensure_workspace() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
