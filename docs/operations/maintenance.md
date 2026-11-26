# 日常运维与故障排查

[文档首页](../README.md) · [项目首页](../../README.md)

普通停止保留数据卷：

```bash
docker compose down
```

**不要使用 `down -v`，除非明确要删除数据。** 删除 PostgreSQL 卷会清空模型/GitHub 设置、对话、Goal、Run 和日志，重建后需重新配置。

数据库启动时按 `persistence/migrations/` 的有序 SQL 文件升级，并在 `schema_migrations` 记录版本；初始化事务使用 advisory lock，失败整体回滚。没有历史表的完整 0001 旧库会被标记 baseline 后继续后续迁移，部分或不认识的 schema 会拒绝启动。新增字段只能追加迁移，不能修改已发布 SQL 或清库。来源快照必须含源码上下文；GitHub 密钥只支持完整、匹配的 Ed25519/OpenSSH 格式。普通重启不是清库。

API 每 5 秒回收过期租约。Goal 生成每 30 秒按当前 `generation_id` 条件续租 90 秒；活跃的正常流式请求不会因固定 deadline 被错杀，续租失败会取消模型调用，进程崩溃后则由回收器置为 `generation_failed`。读取接口不写库，因此状态最多滞后约 5 秒。

过期 `delivering` 交付由同一回收循环置为 `failed`，提示结果未知并允许人工重试核对同一分支，不会自动重新 push。任务存在活跃交付时不能归档或删除。交付回收与生成回收的单次失败分别记录 warning，不影响后续扫描。

Worker 以 `FOR UPDATE SKIP LOCKED` 原子领取不同 Run，`WORKER_CONCURRENCY` 默认提供 2 个槽位；每个运行记录有 30 秒租约并每 2 秒续约，Worker token 继续 fence 事件与终态写入。多个 Worker 可以共存，但宿主与 Compose 同时运行会共享同一队列和资源，应明确控制容量。Compose Worker 自动重启；顶部状态使用心跳，超过 6 秒未更新即显示离线。Worker 启动及此后每 5 秒都会扫描后来过期的 Run，快速重启或其他 Worker 长期存活不会再漏掉恢复。

Redis 只缓存模型列表：运行中缓存读取失败会请求提供方，写入失败不丢弃已获取列表；提供方失败不会回退到过期结果。API 启动时仍要求 Redis 可连接。

依赖缓存卷名为 `repopilot-uv-<仓库摘要>` / `repopilot-npm-<仓库摘要>`，系统不自动清理以免误删。需要释放空间时先停 Worker，用 `docker volume ls` 找到目标仓库对应卷，再仅 `docker volume rm` 明确列出的卷；不要使用会删除其他业务的通用 prune。

## 查看服务状态

```bash
docker compose ps -a
docker compose logs --tail=100 api worker
```

`runtime` 是一次性镜像检查服务，退出码 0 是正常结果。Compose 会自动重启异常退出的 Worker，但仍应查看日志排除持续故障；主动停止后需显式启动：

```bash
docker compose up -d worker
```

不要为了让队列继续执行而重复提交 Run。启动和周期恢复都只接管租约已过期的 `running` Run，不触碰其他 Worker 的未过期任务。接管先轮换 token、清理一次，等待 65 秒让旧 Worker 的在途 Docker create/start 结束，再清理第二次；只有确认成功才写入 `interrupted`，否则保留 `running` 并停止领取。停止请求不会跳过已开始的恢复清理；Compose 的 `stop_grace_period` 为 180 秒。

## 常见问题

| 现象 | 检查方向 |
| --- | --- |
| API 无法启动 | 核对访问密钥及 PostgreSQL、Redis 连通性；两者都是启动依赖 |
| Run 一直排队 | 查看顶部 Worker 心跳、Worker 日志和槽位是否全部被占用；不要重复提交 Run |
| 执行镜像不可用 | 核对 `EXECUTION_IMAGE`，按部署步骤重新构建运行镜像 |
| 模型端点在宿主机，容器访问失败 | 不要使用容器内的 `127.0.0.1`；检查宿主地址解析与监听地址 |
| GitHub clone 失败 | 已保存私钥时使用 SSH，不自动回退 HTTPS；检查公钥授权与仓库权限 |
| 无法解密 GitHub 凭据 | 确认使用原有 `GITHUB_CREDENTIALS_KEY`；新密钥不能解密旧数据 |
| 收到 409 或提交结果未知 | 重新读取当前状态并人工确认，不盲目重发写请求 |
| 环境准备或检查受阻 | 查看实际命令、退出码和日志，检查锁文件、版本约束及检查入口 |

## 数据保护

备份应包含 PostgreSQL 业务数据和独立保管的应用凭据主密钥；GitHub 与模型 API Key 均为 Fernet 密文，但备份仍需同等访问控制。轮换密钥时使用 `current,previous...`，确认旧密文重写后再移除旧项。不要把 `.env`、token、私钥或包含凭据的日志附到公开 Issue。

更新前核对[更新日志](../../CHANGELOG.md) 并备份数据；启动会自动执行新增 SQL 迁移，不以删除数据卷代替升级。
