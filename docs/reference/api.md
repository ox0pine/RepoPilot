# API 概览

[文档首页](../README.md) · [项目首页](../../README.md)

下列业务接口均要求工作台 Bearer；完整请求结构以领域契约和前端 API 类型为准。

| 接口 | 用途 |
| --- | --- |
| `GET /api/settings`、`PUT /api/settings/model` | 模型设置摘要与保存 |
| `POST /api/models/refresh` | 获取模型列表 |
| `GET /api/settings/github`、`PUT /api/settings/github` | GitHub 凭据摘要与保存 |
| `POST /api/settings/github/authorize` | 显式注册 SSH 公钥 |
| `POST /api/tasks/resolve-commit` | 通过已保存 GitHub 凭据解析指定 ref 或默认分支 HEAD，返回规范仓库、实际 ref 和 40 位 SHA |
| `POST /api/tasks`、`GET /api/tasks` | 创建与分页读取任务；`GET` 支持 `limit`、`cursor`、`status`、`repository`、`query`、`archived`，聚合最新 Run/交付摘要 |
| `GET /api/tasks/stats`、`GET /api/tasks/repositories`、`GET /api/tasks/{id}` | 统计、仓库筛选项与详情 |
| `POST /api/tasks/{id}/goal` | 生成、修改或重试 Goal，携带 `expected_revision` |
| `POST /api/tasks/{id}/approve` | 批准最新 `goal_version`，携带 `expected_revision` |
| `POST /api/tasks/{id}/archive`、`POST /api/tasks/{id}/unarchive` | 以 `expected_revision` 归档或恢复非活跃任务 |
| `DELETE /api/tasks/{id}` | 以 `expected_revision` 删除非活跃任务及其关联记录，成功返回 204 |
| `GET /api/execution` | 执行镜像默认值 |
| `POST /api/tasks/{id}/runs` | 显式排队，返回 202；仅提交 `expected_revision`、`goal_version`，环境与检查由系统选择 |
| `GET /api/tasks/{id}/runs`、`GET /api/tasks/{id}/runs/{run_id}` | 最近 50 条 Run 与单次完整详情 |
| `GET /api/tasks/{id}/runs/{run_id}/progress?after_event_id=N` | 无写锁读取状态、交付和之后最多 100 条有序事件；`has_more_events` 指示继续追页，不返回 Patch |
| `POST /api/tasks/{id}/runs/{run_id}/cancel` | 请求取消 |
| `POST /api/tasks/{id}/runs/{run_id}/delivery` | 显式交付非空 Patch，202 返回 `delivering`；Git 操作在请求外执行。可提交受控分支/Commit 模板，进行中/完成请求返回同一状态，失败后仅显式重试 |

409 冲突需重新读取并人工确认。模型服务认证失败返回安全 502，不作为工作台 401 清除登录会话。`GET /api/health` 返回 API 与 Worker 心跳状态；超过 6 秒没有心跳即为离线。

请求体校验失败统一返回 422，`detail` 是逐字段数组：`[{"loc": ["body", "baseline_commit"], "msg": "请输入完整的 40 位十六进制 commit SHA"}]`。前端据 `loc` 末段回填对应输入框，因此字段名与请求体字段名一致；无法归类到字段的错误只显示在整体提示中。

“批准并执行”是前端依次调用批准和创建 Run，并非单个原子 API；批准接口本身不会创建 Run。结果未知时先读取状态，不自动重复 POST。
