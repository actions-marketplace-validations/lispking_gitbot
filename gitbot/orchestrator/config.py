"""加载 GitBot 配置：config.yml + 环境变量（敏感项）。

两种部署形态共用本模块：
- 模板模式：代码与工作区同仓（CODE_ROOT == WORKSPACE）
- 依赖模式（composite action / reusable workflow）：代码在依赖包里
  （GITBOT_CODE_ROOT），状态/文档/配置落在调用方仓库（GITHUB_WORKSPACE）
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

# 模板代码所在位置：action 依赖模式下由 GITBOT_CODE_ROOT 指向 action 包目录
CODE_ROOT = Path(os.environ.get("GITBOT_CODE_ROOT") or Path(__file__).resolve().parents[2])
# 调用方仓库（业务代码、状态与文档的归属）：默认与代码同仓
WORKSPACE = Path(os.environ.get("GITHUB_WORKSPACE") or CODE_ROOT).resolve()


def _layered(name: str) -> Path:
    """调用方可覆盖提示词/模板/示例配置：工作区存在则优先，否则用模板自带。"""
    override = WORKSPACE / "gitbot" / name
    return override if override.exists() else CODE_ROOT / "gitbot" / name


CONFIG_PATH = WORKSPACE / "gitbot" / "config.yml"
EXAMPLE_PATH = _layered("config.example.yml")
PROMPTS_DIR = _layered("prompts")
TEMPLATES_DIR = _layered("templates")
STATE_DIR = WORKSPACE / "gitbot" / "state"
DOCS_DIR = WORKSPACE / "gitbot" / "docs"
AGENTS_MD = WORKSPACE / "AGENTS.md"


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
        raise TypeError(f"{path} 顶层必须是映射")
    return data


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """用户配置覆盖示例默认值：缺键继承示例（避免部分 config.yml 静默丢默认值）。"""
    out = dict(base)
    for key, val in (overlay or {}).items():
        if val is None:
            continue  # 显式空值视为缺省，继承示例默认（避免 steps_per_run: 空导致启动崩溃）
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], val)
        else:
            out[key] = val
    return out


def load_settings() -> Settings:
    raw = _deep_merge(_load_yaml(EXAMPLE_PATH), _load_yaml(CONFIG_PATH))

    base_url = os.environ.get("GITBOT_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("GITBOT_API_KEY", "")
    model = os.environ.get("GITBOT_MODEL", "")

    if not base_url:
        raise SystemExit(
            "缺少 GITBOT_BASE_URL。请在 workflow 中以明文传入，或到仓库 Settings → Secrets and variables → Actions "
            "添加变量 GITBOT_BASE_URL（OpenAI 兼容接口地址，如 https://api.openai.com/v1）。"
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
