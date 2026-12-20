# 提交信息规范（bot 必须遵守）

> 供开发/测试 bot 生成 git 提交信息用。源自 lispking/git-skills 的 Conventional Commits
> 专家级规范，已整合进 GitBot 编排体系；编排器会在 `git commit` 前做最终质检与去署名。

## 格式

```
<type>(<scope>): <祈使句 subject>

<第一段：改了什么、为什么改（动机/背景）>

<第二段：实现要点、取舍、影响；多项用短横线列表>

<footer: Relates to #N / Fixes #N / BREAKING CHANGE: ...>
```

## 类型

| type | 用途 |
|------|------|
| feat | 新功能 |
| fix | 缺陷修复 |
| docs | 仅文档 |
| style | 代码风格/格式 |
| refactor | 重构（不改行为） |
| test | 测试增改 |
| chore | 构建/工具/杂项 |
| perf | 性能优化 |
| ci | CI/CD |
| revert | 回滚 |

## 硬性规则（违反即返工）

- subject：**整行（含 type 前缀）≤50 字符**、祈使句（"Add"而非"Added"）、无句号、英文、首词大写；具体而非含糊
  （用 "implement OAuth2 PKCE flow" 而非 "update auth"）
- 非平凡改动 body **至少 2 段**，段间空行：一段讲 WHAT/WHY，一段讲 HOW 的关键取舍/影响
- **一次提交只讲一件事**；无关改动必须拆开
- footer 引用 issue：`Relates to #N`（有修复关系用 `Fixes #N`）
- **禁止 agent 自署名**：不得自己写 `Co-Authored-By:`、`Generated with/by`、`AI-authored`、🤖 等归属行——写了会被清除
- **角色归属由编排器统一署名**：提交的 author 署名为对应角色（如 `GitBot Developer`），并带 `Bot-Role: developer|tester|orchestrator` 标记；不要自己编造
- 禁止单句提交、禁止 "fix bug" / "update code" 式含糊信息

## 良好示例

```
feat(auth): implement token refresh with rotating pairs

Replace silent session expiry with refresh tokens so API consumers
stay signed in without re-authentication on every access-token TTL.

Use RS256 rotating key pairs; access tokens expire in 15 minutes and
refresh tokens in 7 days. Logout blacklists the refresh token.

Relates to #7
```
