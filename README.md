# RepoPilot

<p align="center">
  <img src="web/public/images/repopilot-logo.png" alt="RepoPilot Logo" width="144">
</p>

<p align="center">
  <strong>从 GitHub Issue 到可审阅、可交付的代码变更</strong><br>
  自托管、人工审批、Docker 隔离执行。
</p>

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)](pyproject.toml)
[![Vue 3](https://img.shields.io/badge/Vue-3-4FC08D?style=flat-square&logo=vuedotjs&logoColor=white)](web/package.json)
[![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?style=flat-square&logo=typescript&logoColor=white)](web/package.json)
[![Docker Compose](https://img.shields.io/badge/Docker_Compose-2496ED?style=flat-square&logo=docker&logoColor=white)](compose.yaml)
[![License: PolyForm Noncommercial](https://img.shields.io/badge/License-PolyForm_Noncommercial-555?style=flat-square)](LICENSE)

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="docs/README.md">使用文档</a> ·
  <a href="docs/development/contributing.md">开发与贡献</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

## 项目简介

RepoPilot 是面向 Python、React 和 Vue 仓库的自托管 AI 编码工作台。它将 GitHub 仓库、固定 commit 和 Issue 绑定为任务来源，先生成实施方案，经人工批准后在 Docker 中修改代码并运行检查，最后集中展示日志、报告和代码差异。

你可以下载补丁，或再次确认后将成果提交到有写权限的 GitHub 仓库修复分支。RepoPilot 不会自动创建、批准或合并 Pull Request，方案审批、结果审阅与最终交付始终由人控制。

<p align="center">
  <img src="docs/images/workbench-diff.png" alt="RepoPilot 审阅页，展示执行状态、检查结果和按文件分组的代码差异" width="100%">
</p>

## 核心特性

- **固定任务来源**：校验 GitHub 仓库、完整 commit SHA 和同仓库 Issue，保存不可变的来源快照与有限的源码上下文。
- **先审方案，再执行**：支持方案生成、反馈修订和版本记录，只有点击“批准并执行”后才会排队运行。
- **自动准备环境**：识别 Python 和 Node.js 前端项目，根据项目声明与锁文件准备依赖、语言服务器和已有检查，无需手填命令。
- **隔离执行与检查**：Worker 以可配置槽位在受限 Docker 容器中执行不同任务，支持增量时间线、取消和崩溃租约恢复。
- **可审阅的成果**：展示实际命令、退出码、Token、报告和懒渲染 Diff，支持下载 Patch 与执行记录。
- **显式交付**：审阅后将非空 Patch 异步提交到有写权限的个人或组织仓库修复分支，不自动创建 PR、批准或合并。

## 工作流程

```mermaid
flowchart LR
    A[固定仓库、commit 与 Issue] --> B[生成与修订方案]
    B --> C[人工批准并执行]
    C --> D[Docker 修改与检查]
    D --> E[审阅报告和代码差异]
    E --> F[下载补丁]
    E --> G[显式提交修复分支]
    G --> H[在 GitHub 人工审阅合并]
```

每次执行都从固定 commit 开始，不继承上一次执行的修改。检查通过仅表示所选命令执行成功，不能代替人工审查或独立验收。

## 快速开始

需要 **Docker Engine / Docker Desktop 和 Docker Compose**。Worker 会挂载 Docker socket，请在可信宿主机上部署。

### 1. 获取代码并配置环境

```bash
git clone https://github.com/ox0pine/RepoPilot.git
cd RepoPilot
test -f .env || cp .env.example .env
```

编辑 `.env`，至少完成以下配置：

- `POSTGRES_PASSWORD`：设置为自己的数据库密码。
- `API_TOKEN`：设置为随机长字符串，用于登录工作台。
- `GITHUB_CREDENTIALS_KEY`：按照[配置指南](docs/configuration/environment.md)生成，用于加密 GitHub 与模型凭据。请独立备份，轮换时保留旧密钥直至旧密文完成重写。

已有本地副本时无需重复克隆；配置命令会保留现有 `.env`。

### 2. 启动服务

```bash
docker compose up -d --build --wait
docker compose ps -a
```

访问 [http://127.0.0.1:8081/](http://127.0.0.1:8081/)，使用 `API_TOKEN` 登录。启动命令会同时构建执行镜像并启动 Worker；`runtime` 服务成功退出属于正常状态。

### 3. 创建第一个任务

1. 在设置中配置模型端点、API Key（如需要）和模型，再保存 GitHub token。权限要求见[外部服务设置](docs/configuration/integrations.md)。
2. 粘贴 GitHub Issue 自动填充仓库；解析分支/默认分支 HEAD 或填写完整 40 位 commit SHA，确认后创建。
3. 审阅生成的方案，必要时提交反馈，然后点击“批准并执行”。
4. 查看执行结果与代码变更，下载补丁，或单独点击“提交修复分支”。

完整说明见[部署指南](docs/operations/deployment.md)和[使用指南](docs/guide/workflow.md)。

## 文档

| 内容 | 文档 |
| --- | --- |
| 环境变量、端口和加密密钥 | [配置参考](docs/configuration/environment.md) |
| 模型连接、GitHub 权限与 SSH | [外部服务设置](docs/configuration/integrations.md) |
| 方案修订、执行、取消和分支交付 | [使用工作台](docs/guide/workflow.md) |
| 部署、维护、数据保护与故障排查 | [部署指南](docs/operations/deployment.md) · [运维指南](docs/operations/maintenance.md) |
| 本地开发、验证命令与代码结构 | [开发指南](docs/development/contributing.md) · [架构说明](docs/development/architecture.md) |
| 容器隔离、资源限制和 API | [安全边界](docs/reference/security.md) · [API 概览](docs/reference/api.md) |

## 安全与使用边界

- 当前支持 Python 和 Node.js 前端项目，不支持其他语言执行器、执行中反馈或继承前次修改。
- 依赖准备可能联网下载并执行第三方安装脚本；模型工具执行阶段断网。沙箱不等于对任意恶意代码的绝对安全保证。
- 所有持有访问密钥的成员共享工作台数据与凭据，不提供多租户隔离。
- GitHub token/私钥和 Planner/Executor 模型 API Key 均加密保存并支持密钥轮换；仍需保护数据库与备份。
- 日常停止使用 `docker compose down` 以保留数据卷；除非明确要删除数据，否则不要使用 `docker compose down -v`。

## 参与贡献

欢迎提交可复现的问题、文档改进和代码变更。开始前请阅读[本地开发与贡献](docs/development/contributing.md)，提交时说明影响范围与实际验证结果，不要包含凭据或真实用户数据。

## 许可证

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)，允许许可证定义的非商业用途；商业使用需另行取得权利人授权。该许可证不是 OSI 批准的开源许可证，本项目属于源码可用项目。具体授权范围及条件以许可证全文为准。
