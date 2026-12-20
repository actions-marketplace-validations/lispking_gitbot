# AGENTS.md — 项目约定（供 GitBot 各角色 bot 与人类协作者共同遵守）

> 这是给 agent 看的「项目说明书」。保持简短、可执行；GitBot 的需求分析师会据此写验收标准，
> 开发/测试 bot 会据此跑命令。按你的项目实际情况修改下面的命令。

## 构建与测试命令

```bash
# 安装依赖（与 CI 完全一致）
pip install -r gitbot/requirements.txt -r gitbot/requirements-dev.txt

# 静态检查 / lint（与 CI 完全一致）
ruff check gitbot scripts tests

# 运行全部测试（测试 bot 的验收硬判据，与 CI 完全一致）
python -m pytest tests/ -q
```

## 验收标准要求

- 每条需求的验收标准必须能被上面的测试命令覆盖。
- 测试失败即验收不通过；不允许「修改产品代码让测试变绿」以外的绕过手段。

## 代码约定

- 语言/框架：Python 3.10+（编排器/脚本）；GitHub Actions（运行时）
- 目录结构：`gitbot/` 编排器与提示词；`scripts/` 发布工具；`tests/` pytest 套件；`.github/workflows/` CI/发布/编排
- 提交信息：Conventional Commits（feat/fix/docs/...）
- 不要提交密钥、凭证、`.env`。

## 测试策略

- 新增行为必须附带测试；修复 bug 必须先有复现测试。
- 测试文件位置：`tests/`（pytest，命名 `test_*.py`）

## 禁止事项

- 不要修改 `.github/workflows/` 下的编排工作流（除非 issue 明确要求）。
- 不要动 `gitbot/state/`（编排器状态）。
