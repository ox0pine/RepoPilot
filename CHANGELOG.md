# 更新日志

本文件记录功能演进、重要修复、运维变更和对应的历史验证。项目介绍与快速开始见 [README.md](README.md)，当前配置、使用、运维与开发说明见 [docs/](docs/README.md)。旧记录中的规划路径保留为历史引用，不作为当前文档入口。

记录按新到旧排列。同一天的阶段按实施顺序倒序列出；未记录日期的早期事项单独归档，不推测日期或补造版本号。测试计数、部署状态及临时验收产物只代表记录当时的观察，不保证后续版本仍然成立。

## 未发布

### 租约恢复、成果安全与状态一致性修复

- Worker 启动后每 5 秒继续扫描后来过期的 Run，快速重启或其他 Worker 长期存活不再漏掉恢复；仍复用行锁复核、token 轮换、65 秒两阶段容器清理，清理未确认前不写终态。
- Goal 生成每 30 秒按 `generation_id` 条件续租 90 秒，活跃 SSE 不再被固定 deadline 错杀；续租失败会取消模型请求，进程崩溃仍由原回收器终结。API 同时回收过期交付为可人工核对的失败，不自动重试 push；交付创建统一按 Task→Run→Delivery 加锁，活跃交付禁止归档和删除。
- LSP 取消通知或会话清理失败不再吞掉 `CancelledError`；符号、引用及归一化列表在 200 项边界显式返回 `truncated`/`omitted`，同一次结果归一化复用按路径读取，下一快照重新读取。
- 控制面子进程在 leader 退出后仍清理原进程组，任务取消、drain 和最终 wait 都有独立清理期限；环境命令在 leader 退出后继续受原 deadline/8 MiB 限制并处理非阻塞 EAGAIN。模型列表改为分片流式读取，解压后累计最多 256 KiB，超限停止后续块且不泄漏上游错误文本。
- Patch 检测完整控制面凭据时直接失败并清空成果；多行凭据按 unified diff hunk 的旧/新版本重建检测，不再保存整串替换后的可交付 Patch，持久层增加同样的拒绝式防御。基线所有嵌套 `.gitignore` 参与新文件过滤，final 新规则不影响过滤；`write_file` 改为临时文件关闭后通过硬链接原子新建，写/关闭/发布失败不留下部分文件或覆盖竞态文件。
- 前端读写请求取消域分离，刷新/筛选不再中止归档和删除，写后始终按 session 对账并可靠释放操作锁；分页轮询保留后续页，并按已加载活跃 ID 更新生成、Run 与交付状态。RunPanel 只在 Run ID/Patch 实际变化时重置展示，事件更新不折叠详情或重复解析 Patch。
- Compose 现在实际传递 `EXECUTION_BASELINE_TIMEOUT` 与 `EXECUTION_FINAL_TIMEOUT`，不再静默使用默认 180/300 秒。

验证：独立临时 PostgreSQL/Redis 上完整后端 **709 passed, 55 skipped**（当前用户无 Docker socket 权限，未启用真实 Docker 场景），保留一条既有 SSH DSA 弃用警告；前端 **30 passed**，`vue-tsc --noEmit` 与 Vite 生产构建通过；全仓 Ruff 通过；Compose 用非默认 231/232 秒确认 API/Worker 均收到配置。真实 Chromium 配合受控 API 响应确认交付中归档/删除禁用，并在连续两次增量 progress 后保持事件和 Patch 展开，控制台无错误；未连接真实 GitHub、模型提供方或 Docker 执行链路。临时服务、数据库文件及 Conda 环境验证后均已删除。

### Agent 效能、实时工作台与长期演进

- 容器搜索改用有界 `rg --fixed-strings --json`，显式排除依赖/VCS目录并安全截断长行；新增 `list_files`/`delete_file`，删除仍需文件 hash。普通工具复用长驻 Helper，避免反复 `docker exec` 和 LSP 冷启动。uv/npm 使用按仓库 URL 隔离的 named volumes，不挂宿主目录、不跨仓库共享。
- Goal 与执行模型改用 SSE，连接/空闲读取超时为 10/180 秒，不再使用 60 秒总超时；最终响应仍严格校验，思维链不保存。执行上下文保留最近四个完整批次，旧输出折叠为有界事实，并固定维护修改文件/失败尝试；单轮 128 KiB、累计 2 MiB 预算不变。baseline/final 检查分别默认 180/300 秒，可通过环境配置。
- 新增 Planner/Executor 分角色模型设置，Executor 默认可继承 Planner；两份 API Key 与 GitHub 凭据统一使用 Fernet/`MultiFernet` 加密和轮换。启动会把旧模型明文 Key 迁移为 `enc:v1:` 密文；已有非空 Key 时必须提供原主密钥。
- 数据库改为有序 SQL 迁移与 `schema_migrations`，0001 覆盖原有 schema，0002–0006 分别加入任务归档、Worker 心跳、Run 租约、Executor 设置和交付模板。完整旧库可 baseline 后继续升级，部分/未知 schema 和失败迁移安全回滚。
- Worker 移除全局单实例执行锁，改用 `FOR UPDATE SKIP LOCKED`、30 秒可续约 Run 租约和现有 token fencing；`WORKER_CONCURRENCY=2` 默认支持两槽，允许 1–8。启动只接管过期租约，保留两阶段容器清理，停止请求不跳过恢复。心跳经 `/api/health` 和顶部状态显示，Compose 自动重启 Worker。
- 任务列表聚合最新 Run/交付状态，支持仓库筛选、搜索、归档/恢复和 revision-fenced 删除。新建任务可从 Issue 填充仓库并解析分支/默认分支 HEAD；来源快照有界纳入最新与维护者评论。
- Run 读详情/增量 progress 不再争抢行写锁；前端时间线显示阶段、轮次、工具耗时与 Token，活跃轮询不重复传输 Patch。Diff 支持 C-quoted/空格路径、重命名和二进制，按文件折叠并每批最多 300 行懒展开。
- 交付按仓库 `permissions.push` 支持有写权的组织仓库；POST 202 后在请求外执行 Git，保留单飞、租约和远端冲突核对。分支/Commit 默认带入 Issue、Run、Goal，可显式使用受控模板，失败只手动重试，不创建 PR 或合并。
- 新增 GitHub Actions（Ruff、后端 pytest、真实 Docker 场景、Vitest、前端构建）以及 Patch、增量事件、来源输入和 store 竞态测试。全仓 Ruff 基线告警清零。专用 `repopilot` Conda 环境补入 ripgrep；CI 宿主显式安装 ripgrep，真实容器测试改验隔离缓存卷并排除 Helper 进程误报。临时测试服务环境和数据在验证后删除。

验证：独立临时 PostgreSQL/Redis 上全量后端 `671 passed, 55 skipped`（当前用户无 Docker socket 权限，未启用真实 Docker 场景）；全仓 Ruff 通过；前端 `19 passed`，`npm ci`、生产构建与 Compose 配置通过。真实浏览器覆盖登录、任务聚合/搜索、Worker 离线、Run 时间线/Token、Patch 展开、Issue 自动填充及 390px 无横向溢出。测试中的 DSA 公钥用例仍产生一条上游弃用警告。

### Worker 恢复与交付异常边界修复

- Worker 启动恢复改为两阶段容器确认：先清理现存容器，再等待 65 秒（覆盖旧 Docker CLI 最长 60 秒请求和锁丢失检测），再次清理后才写入 `interrupted`。旧 Worker 已提交但延迟可见的 create/start 不再因第一次扫描为空而被误认为清理完成；第二次清理失败仍保留 `running`。停止请求只阻止领取新任务，不跳过恢复清理。
- Compose 的 Worker `stop_grace_period` 从 60 秒提高到 180 秒，避免 65 秒恢复窗口尚未结束就强杀 Worker；第二次清理后、写终态前仍会再次检查 advisory lock，锁丢失时不写过期结果。
- 交付时缺少或配置错误的 `GITHUB_CREDENTIALS_KEY` 现在记录明确的配置错误并返回 503，不再落入通用异常分支、返回未处理 500 并误记为“修复分支提交已取消”。客户端取消仍按取消记录，其他异常统一使用安全的失败信息并释放交付租约。
- 新增恢复回归：第一次清理后迟到的容器必须被第二次清理移除，且不能重放工具；第二次清理失败必须保留 `running`。新增交付回归：主密钥异常必须返回可操作的 503，持久化错误与 API 错误一致。
- 验证：专用 PostgreSQL/Redis 上最终全量后端 `501 passed, 55 skipped`（未启用真实 Docker 场景）；Worker/交付定向回归 `24 passed, 4 skipped`；`docker compose config -q` 通过；Worker 与交付模块 LSP 无诊断。全仓 Ruff 仍为基线的 99 项，本次未新增；交付、进程及其新增测试的定向 Ruff 全部通过。

### 子进程输出限额与终止时序修复

- `execution/process.py` 不再先等待进程退出、后读取 stdout/stderr 收集任务。此前收集器超过字节限额后停止读取，但子进程可能因管道已满而阻塞，导致输出超限被拖成超时；现在同时等待退出与收集任务，超限异常立即中断等待并终止整个进程组。
- 异常清理改为先终止并取消原任务，再排空 stdout/stderr（不保留额外输出），最后等待退出。asyncio 要等所有管道断开后才唤醒 `Process.wait()`，原顺序在 macOS 上会因未读管道数据永久卡住，即使进程退出码已经是 `-9`。
- 新增 `tests/test_process.py`，用退出受控、stdout 已超限且终止后仍有未读数据的阻塞进程复现两层时序缺陷；测试带外层超时，原实现会稳定失败，修复后立即抛出 `OutputLimitExceeded` 并确认发送进程组终止信号。
- 验证：专用 PostgreSQL/Redis 上全量后端 `498 passed, 55 skipped`（未启用真实 Docker 场景），共享调用方定向回归 `44 passed, 7 skipped`；两个改动文件的 Ruff 检查通过，进程模块 LSP 无诊断；macOS 宿主和 Linux Python 3.12 容器中写入 1 MiB、限额 1 KiB 的真实阻塞子进程均在 0.01 秒返回 `OutputLimitExceeded`，不再等待 5 秒超时；前端 `npm --prefix web run build` 通过。

### 审阅界面收尾：详情列加宽与重复信息删除

按 slop 检查表逐屏复核了登录、任务列表、新建任务、任务详情（补丁与检查）、设置对话框及深色主题，没有命中任何一条：单一中性阶梯加 logo 的钴蓝强调、lucide 单尺寸单描边、零 emoji、400/500 两档字重、tabular 数字、一条缓动曲线、`prefers-reduced-motion` 全部关闭、补丁与检查表本身是这屏的主视觉。只做三处收尾：

- 详情页单独加宽到 `--content-width-detail: 1120px`：补丁此前只能在 916px 里排 12px mono，1440 视口右侧还空出约 200px；现在补丁可用 1076px，列表仍 960、新建任务仍 720。
- 任务列表标题下的一行不再重复筛选 chip 的数字：原文本列了待批准/生成失败/已批准，合计 4 项却写“5 项任务”，与 chip 完全重复；改为固定说明“每项任务固定一个仓库、一个 commit 和一个 Issue。”，计数只由可点的 chip 提供。
- 同屏用 `margin: -8px 0 16px` 抵消 header 的 24px，改为 header `margin-bottom: 16px` + filters `margin: 0 0 16px`；API Key 占位符“输入访问密钥；免密服务可留空”与下方帮助重复同一条件，占位符收敛为“输入访问密钥”。

保留未改：`.creation-note svg` 与 `.next-step > svg` 的 `margin-top: 3px` 是按 13px/1.7 行高对 16px 图标做的光学居中，属于“正好居中的奇数取值”。

验证：`npm --prefix web run build`（`vue-tsc --noEmit` + Vite）通过；1440 视口实测 `.task` 宽 1120、补丁区宽 1076 且 `scrollWidth == clientWidth`（色带满宽、无横向滚动），列表 header/filters/card 间距 16/16；390×844 视口复测补丁区 322 宽、页面无横向溢出（行号降为单列 40px 并折行）。

### 读取接口去写化与生成租约回收

三个读接口此前都会写库：`detail` 先 `recover_expired` 再 `SELECT … FOR UPDATE` 就地判定过期，`list` 与 `stats` 各跑一条全表 UPDATE。前端按 revision 合并列表行，于是每次轮询都可能凭空推进 revision。

- 读接口不再写库：`detail` 改用 `_read_row`（`SELECT … FOR SHARE`，只保证详情快照一致），`list`/`stats` 删除 `recover_expired`；`start_generation`、`complete_generation`、`fail_generation`、`approve` 仍在行锁内回收，写路径照旧判定“尝试已过期”。
- 回收改由 API 生命周期任务执行：新增 `reap_generation_leases`，在启动检查（`database.initialize()`、设置读取、Redis ping）全部通过后创建，每 `GENERATION_REAP_SECONDS = 5` 秒调用一次 `recover_expired()`；单次失败只记 warning 并继续下一轮，关停时先 `set()` 再取消并 `gather`。多实例并发回收是幂等 UPDATE，不需要额外锁。代价是过期状态最多滞后约 5 秒。
- 过期扫描补部分索引：`TaskRow` 新增 `tasks_generation_lease (generation_deadline) WHERE status = 'generating'`，回收语句只扫生成中的行，不再全表扫描。
- 测试：`test_single_generation_and_expired_result_cannot_overwrite` 改为先断言读接口保持 `generating` 且 revision 不变，再显式 `recover_expired` 验证 `generation_failed`、错误文案与 revision +1（迟到结果不可覆盖的断言保留）；新增两个回收循环测试，一次成功扫描即停、单次失败不终止循环。
- 文档：`docs/operations/maintenance.md` 说明回收任务与“读取不写库、状态最多滞后 5 秒”。

验证：`ruff check src tests` 98 项，类别与改动前一致（本次未新增）；后端 `pytest tests` 497 passed、55 skipped（未设 `REPOPILOT_DOCKER_TESTS=1`，Docker 场景跳过）；在独立 schema 上跑 `Database.initialize()`，`create_all` 建出 `tasks_generation_lease … WHERE (status = 'generating')` 并播种单行设置；实际启动 API 后把任务置为过期 `generating`，连续 3 次 `GET /api/tasks/{id}` 与 `GET /api/tasks/stats` 全部返回 `generating`、revision 2（读不写），7 秒后同接口返回 `generation_failed`、`目标生成已中断，请重试`、revision 3。

### 冗余实现与死字段删除

同一事实此前在多处各存一份，其中 6 处已经互相漂移。本轮每类事实只保留一个定义点：

- 上限常量统一到 `domain/limits.py`：此前引擎按 255、持久层按 256 计数，现在两边都用 255，`append_event` 与引擎预算不再各自预留终态名额。`RunDetail.events` 改为取最新 255 条，因此写满日志时终态事件不会成为被丢弃的那条。
- 脱敏统一到 `domain/secrets.py`：删除引擎与持久层各自的实现，保留 dict 键脱敏与“长密钥优先”排序。
- GitHub 请求头与客户端构造统一到 `integration/github_http.py`（固定 `api.github.com`、`follow_redirects=False`、`trust_env=False`），四份头字典与四次构造调用合并；各模块的状态码→异常映射保留，因为操作语义不同。
- 忽略目录统一到 `repo_policy.IGNORED_DIRECTORIES`。容器侧程序的 `python3 -I -S` 无法 import 宿主包，因此 `container_helper.py` 保留一份完全相同的字面量，并由 `container_helper` 注入给 `environment.py`，容器侧只剩一个定义点。后果是 `vendor/`、`.next/`、`.nuxt/`、`.pytest_cache/` 等目录不再出现在 Patch 中。
- revision 守卫与活跃 Run 查询统一到 `persistence/runs.py` 的 `expect_revision`、`active_run_id`；过期字段表统一为 `persistence/tasks.py` 的 `_expire_values`。
- 模型 API Key 的“沿用已保存值”规则统一到 `domain.settings.resolve_api_key`，缓存键与落库值不再可能分叉。
- 路径校验统一到 `execution/paths.py`，`./calc.py` 与 `calc.py` 归一化为同一身份；容器侧的 sha256 比较是唯一权威校验，宿主删除第二份“先读后改”门闩。
- 子进程执行统一到 `execution/process.py`：Git 克隆、补丁生成与交付三处的输出上限、超时、进程组清理共用一套算法。`os.killpg` 的 `EPERM` 视为“已无法从当前会话发送信号”，修复了 macOS 上长期存在的 `test_patch_limit_never_returns_truncated_applicable_patch` 失败。`environment.py` 的超时终止改为杀整个进程组，不再只杀 `/bin/sh`。
- Git 可信环境统一为 `execution.git.base_git_environment`，补丁生成不再拼装第二份环境。
- 前端错误分类统一到 `lib/errors.ts`，状态文案统一到 `lib/taskStatus.ts`，请求门闩统一到 `lib/liveRequest.ts`：任务列表与详情从此显示同一套状态文案（`待生成/生成中/待批准/已批准/生成失败`，列表页原先多出“方案”二字）。
- 422 响应改为逐字段数组，前端据 `loc` 回填输入框。来源链接规则只保留在后端，前端删除 65 行重复校验与失焦即时提示；失焦提示是本次有意的取舍。
- 任务详情不再因自身变更触发列表与统计的二次请求，改为按 revision 就地合并列表行。
- 删除死字段与纯转发层：`app.state.database/redis`、`Workspace.image_id`、`GitAuthContext.strategy`、LSP `analysis_event`、`statsLoading/statsError`、`application/runs.py`（4/4 方法纯转发，路由直接使用 `RunRepository`）。
- 部署单源化：`deploy/api.Dockerfile` 与 `deploy/worker.Dockerfile` 合并为 `deploy/service.Dockerfile` 的 `api`/`worker` target，基础镜像统一为 `python:3.12-slim-bookworm`；`compose.yaml` 用 `x-app-environment` 锚点消除 api 与 worker 的重复环境块。
- 测试夹具单源化：新增 `tests/conftest.py`（隔离 schema、Docker 工作区工厂、API 客户端工厂）与 `tests/factories.py`（来源、Goal、已批准任务、已完成 Run），删除 5 处重复来源构造、3 处 Docker 夹具、2 处 API 客户端装配与 54 个冗余 `@pytest.mark.asyncio`（`asyncio_mode = "auto"` 已覆盖）。
- `bcrypt` 测试依赖保留：仓库里确实没有 `import bcrypt`，但 `cryptography` 在序列化 OpenSSH 口令保护私钥时需要它——实测移除后 `test_encrypted_private_keys_are_rejected` 报 `UnsupportedAlgorithm: Need bcrypt module`，因此在 `pyproject.toml` 的 `dev` 组恢复并注明原因（运行镜像默认不装 `dev` 组，不受影响）。
- 验证：`ruff check src tests` 从 112 项既有告警降至 98 项（无新增规则类别）；宿主 `pytest tests` 495 passed、55 skipped，`REPOPILOT_DOCKER_TESTS=1` 全量 550 passed、0 skipped（含新增 `test_dot_prefixed_read_allows_same_file_edit` 与“终态 `state` 事件恰好一条”断言）；`docker compose config -q`、`docker compose build api worker web`、`docker compose up -d --wait` 通过（`runtime` 正常 `Exited(0)`），`/api/health` 返回 `{"status":"ok"}`；`baseline_commit=abc` 的 `POST /api/tasks` 实测返回 `{"detail":[{"loc":["body","baseline_commit"],"msg":"请输入完整的 40 位十六进制 commit SHA"}]}`；浏览器实测该字段下显示后端中文错误且焦点落到该输入框，任务详情与列表状态文案一致，批准后仅出现批准/Run 请求、无额外列表与统计请求。

### 依赖与配置收敛

- 移除没有直接导入的运行时依赖声明：`openai-agents`、`mcp`、`jsonschema`、`pyyaml`、`alembic`、`docker` SDK、`tree-sitter`、`tree-sitter-python`、`anyio`。模型调用实际走 `httpx`，容器操作走 Docker CLI，`pyyaml` 与 `anyio` 仍由 `uvicorn[standard]`、`fastapi` 间接带入；`uv.lock` 由 74 个包降至 40 个。
- 补上 `execution/environment.py` 实际导入但未声明的 `packaging`，避免只装运行时依赖的镜像在环境探测时报 `ImportError`；测试组补充 `bcrypt`，`tests/test_github_settings.py` 序列化 OpenSSH 加密私钥时依赖该模块。
- 宿主环境与运行镜像分工收敛：`environment.yml` 只负责 Conda 与可编辑安装，运行时依赖和 `dev` 额外项统一从 `pyproject.toml` 解析；API/Worker 镜像继续用 `uv sync --locked` 安装 `uv.lock`。删除 `requirements-dev.in`、`requirements-dev.txt` 与 uv 管理的 `.venv`、`.python-version`。
- `deploy/api.Dockerfile`、`deploy/worker.Dockerfile` 改为 `uv sync --locked --no-editable`，镜像按锁文件安装，不再由 pip 现场解析；宿主开发命令恢复为 `conda env create --file environment.yml` / `conda activate repopilot`。
- 验证：`uv lock --check` 通过；`conda run -n repopilot ruff check src tests` 与改动前一致（112 项既有告警，未新增）；新建临时 Conda 环境并连接临时 PostgreSQL/Redis 运行后端测试，494 passed、54 skipped、1 failed，失败项 `test_patch_limit_never_returns_truncated_applicable_patch` 为 macOS 上已记录的 `os.killpg` EPERM 问题，与本次依赖变更无关；`deploy/api.Dockerfile` 与 `worker.Dockerfile` 构建成功并在锁文件下安装。

### 截图复核后的三处修正

- 批准吸底栏改用 `--surface-hover` 并加 `--shadow-bar` 投影：与白卡片同色时，滚动中的方案文字看起来像被截断而不是被浮层盖住。
- 元信息分隔点由边线色改为 `--text-muted`，12px 下 `·` 原本几乎不可见。
- 窄屏代码差异长行改为折行：超过 640px 时仍用单列行号，但 `white-space: pre-wrap` 并取消 `max-content` 行宽，手机上不再需要横向拖动才能读完一行。

### 文档：README 增加审阅页截图

- 新增 `docs/images/workbench-diff.png`（1280×820），放在项目简介之后，展示执行状态、检查通过情况与按文件分组的代码差异。
- 验证：README 中的相对路径指向已存在的文件，GitHub 渲染宽度下无横向溢出；截图取自真实前端构建，数据为临时 stub 生成的示例内容。

### 深色主题、列表筛选与长页面导航

- 深色主题：`styles/theme.ts` 改为 light/dark 两套调色板，新增 `--on-accent`（主操作上的文字）与 `--shadow-float`（按方案取值，深色下不是浅色阴影）；`styles/scheme.ts` 跟随系统 `prefers-color-scheme`，`App.vue` 同步切换 Naive 的 `darkTheme`。`index.html` 在样式加载前先绘制页面背景，深色窗口不会先白闪。
- 任务列表按状态筛选：`GET /api/tasks` 新增 `status` 参数（非法值 422），持久层在 keyset 边界之前应用筛选，因此分页在筛选内继续推进；前端只显示当前确实有任务的状态并带数量，筛选态下的空态提供“查看全部任务”。轮询仍只用首页按 id 合并，筛选态下首页即全集时才会移除已不匹配的行。
- 长页面导航：任务详情增加吸顶页内导航（方案 / 执行 / 记录）。记录把历史与来源快照合为一段，因为两段都是折叠行、无法各自滚到顶部；滚到页尾时以最后一段为准。
- 窄屏补丁保留一列行号：≤640px 隐藏旧行号与 +/− 号，只留 40px 行号列（新增行取新行号，删除行取旧行号），不再整体隐藏。
- 设置对话框改为异步组件，打开时才加载；入口包 gzip 165.17 → 120.48 kB，对话框自身 63.76 kB 按需加载。
- 设置新增“外观”页：跟随系统 / 浅色 / 深色三选一，写入 `localStorage` 的 `repopilot.theme`；`index.html` 在样式加载前读取该值绘制背景，固定深色时刷新不会白闪，原生控件与滚动条随解析后的方案切换。
- 验证：`npx vue-tsc --noEmit` 与 `npm --prefix web run build` 通过。后端 `pytest tests`：494 passed、54 skipped、1 failed；失败项 `tests/test_workspace.py::test_patch_limit_never_returns_truncated_applicable_patch` 在未改动的 HEAD worktree 上同样失败（macOS 上 `os.killpg` 返回 EPERM），与本轮无关。新增 `test_list_filters_by_status`（筛选 + 游标在筛选内推进）与 `test_api_list_filters_by_status`（含非法状态 422）。浏览器实测：筛选发出 `?status=awaiting_approval`、离开筛选的任务在轮询后被移除并出现筛选空态、深色下正文/次级/弱化/强调对比度为 15.81/7.97/5.13/7.31 与主按钮文字 7.91、外观三态切换后 `localStorage` 与 `color-scheme` 同步且刷新后保持（系统深色 + 固定浅色、系统浅色 + 固定深色、回到跟随系统后系统切换实时生效）、390px 下外观分类为三列且单列行号与吸顶导航正常、两种方案与两种宽度下均无横向溢出与控制台错误。未连接真实后端、Docker 或模型服务运行。

### 审阅界面可用性修复

- 方案的批准行动改为吸底栏：`GoalCard` 去掉 `overflow: hidden`（它会破坏 sticky），`.goal-actions` 改为 `position: sticky; bottom: 0`，内层圆角按 12 − 1 = 11 计算。此前等待批准时按钮位于 800px 方案卡底部、落在 1440×900 首屏之外。
- 进入任务列表只请求一次：删除 `WorkspaceView` 的重复 `onMounted(refreshTasks)`，保留 `TaskListView` 中带说明的那次。
- 列表状态列对齐：`.row-meta` 由 flex 改为 `88px 104px` 两列网格，圆点与时间各自成列；窄屏回到 flex 换行。
- 时间统一为 `web/src/lib/time.ts` 的单一格式（`2026/11/1 10:13`，无秒），替换列表的短日期与详情/执行的 `toLocaleString`。
- 合并近似色：删除 `--code-bg`，代码块改用 `--surface-hover`；对话框阴影改为由 `--text` 派生的 `color-mix`，不再硬编码 RGB。
- 列表在存在“方案生成中”任务时每 3 秒静默轮询：只按 id 合并首页字段，不重排、不改分页游标、不中断任何在途请求；手动刷新会取消待执行轮询，状态离开生成中即停止。
- 验证：`npx vue-tsc --noEmit` 通过；用本地 API stub 在浏览器验证——进入列表只有 1 次 `/api/tasks` + 1 次 `/api/tasks/stats`，三行状态圆点 x=1011、时间 x=1115 对齐，日期均为同一格式；生成中的行在 6 秒内自行变为“待批准”且此后请求数不再增长；给方案卡注入 1400px 内容后，批准栏在 scrollY 0 与 600 时固定在 835–900，越过卡片后回到卡片底部；代码块背景与对话框阴影均为令牌派生值；390px 无横向溢出，列表元信息行列恢复为换行布局。未连接真实后端、Docker 或模型服务运行。

### 审阅界面视觉统一

- 统一排版尺度：所有工作台页面共用 32px 页边距与一条 960px 内容列，切换页面时左边缘不再跳动；新建任务表单收敛为 720px 的行宽。页面标题统一为 26px/500，层级只靠字号与颜色区分，代码里不再出现 600 字重。
- 状态由四色标签改为圆点加文字（`.status`），任务列表、任务详情与执行记录共用一套；侧栏选中态改为中性底加细线，强调色只留给每屏唯一的主操作（列表页的“新建任务”、表单的“创建任务并生成方案”、详情的“批准并执行”）。
- 代码变更由纯文本 `<pre>` 改为真实差异视图：按文件分组，显示新旧行号、hunk 头与 +/- 语义色，分组头给出 +N/−M 统计；检查区改为“阶段 · 命令 · 结果”对齐的行式列表，执行报告改为正文块。这三块由此形成明确的主次：补丁最大、检查次之、报告最轻。
- 标识符统一为等宽小键帽（`v2`、`#218`），只出现在方案头、任务元信息与执行头；反馈框快捷键改为 keycap。
- 图标统一为 lucide 16/18px、1.5 描边、8px 间距；删除仓库与 Issue 元信息里不承载信息的 ExternalLink 图标。
- 间距回到 4px 网格（3/7/13/14/22 → 4/8/12/16/24），侧栏 232→248、桌面导航行 44→36、输入框 42→40，设置两栏的 `.help` 统一为 13px。
- 文案：commit 占位符与下方说明不再重复，说明改为“不接受分支名或短 SHA”；任务数量表述统一为“N 项…”。
- 动效：统一缓动与两档时长（140/200ms），加载指示 2s→1.1s，折叠箭头改为命名过渡。
- 验证：`npm --prefix web run build`（vue-tsc + vite）通过；用本地 API stub 在 1440px 与 390px 浏览器验证登录、任务列表、新建任务、待批准与已批准详情（含真实 `git diff` 渲染、检查列表、交付块）与设置对话框两栏，控制台无错误、无横向溢出。未连接真实后端、Docker 或模型服务运行。

### 界面结构与排版重做

- 删除公开介绍页：根路径 `/` 不再渲染营销式首页，未登录进入登录页，已登录进入任务列表；登录页收敛为单列，去掉重复的品牌、标题与按钮文案。
- 任务列表成为唯一任务入口：用一行文字汇总数量与待处理项，取代四张统计卡；删除常驻的“模型与 GitHub 配置”卡与“最近任务”卡，侧栏不再重复列出任务，只保留新建、任务与设置。窄屏不再展开抽屉，顶栏直接提供新建、设置与退出。
- 任务详情按决策顺序重排：顶部为仓库/Issue/基准 commit 元信息，其下是本页唯一的下一步（生成、生成中、失败重试或等待执行），再是当前方案、执行与结果，历史记录与任务来源快照收进折叠项；执行面板按代码变更 → 检查 → 报告 → 交付排列，技术信息合并到“执行信息与日志”。
- 排版由全局衬线改为系统无衬线，代码、SHA 与日志使用等宽字体；删除 eyebrow 小标题、01/02/03 编号卡、圆形步进点与步进条、假骨架条、重复的字段角标与 GitHub 徽章、设置对话框的 80px 阴影与链接箭头，以及设置标题上的装饰图标。
- 视图与样式按产品词汇命名（`TaskListView`、`NewTaskView`、`TaskDetailView`），删除 `DashboardView` 与 `HomeView`；`index.html` 描述与标题改为与实际产品一致。
- 品牌图转为 512px 透明 PNG（7 KB），替换原 317 KB 的 JPEG，用于站点图标与界面标志。
- 验证：`vue-tsc --noEmit` 与 `vite build` 通过；使用本地 API stub 在浏览器验证登录、任务列表、新建任务校验、任务详情（待批准/生成中/生成失败/已批准四种状态）、执行面板与设置对话框，1440px 与 390px 无横向溢出。未连接真实后端、Docker 或模型服务运行。

### 仓库首页展示

- 参考 WebMonitor 的居中介绍与 CodeRunner 的技术标签风格，调整 README 的 Logo、中英文定位、图标章节、技术栈表格及项目结构，补充首次克隆步骤。
- 添加链接到本仓库声明文件的静态技术栈、部署方式与许可证徽章；这些标签不代表 CI、构建或安全验证状态。保留人工批准、显式交付、共享凭据与 PolyForm 非商业授权边界。
- 更新 GitHub Topics，覆盖 AI 编码、Python/FastAPI、Vue/TypeScript、Docker、自托管与人工审批，并回读确认。
- 验证：README 的 24 个本地链接、资源与锚点有效，代码围栏配对；GitHub Markdown API 渲染成功，渲染内容在自定义预览样式下以 1280px/390px 宽度检查，无横向溢出，Logo 与 5 个徽章均加载。未验证 GitHub 仓库页面最终样式，未运行应用构建或集成测试。

### 项目文档重组

- 重写 README，聚焦项目介绍、功能、快速开始和文档导航，不添加未经验证的徽章。
- 新增 `docs/` 文档入口，按配置、使用、运维、开发和参考分类，迁移环境变量、外部服务、执行工具、安全限制与 API 说明。
- 补充仅使用 Docker 时生成 GitHub 加密主密钥的操作，以及 Linux 宿主模型地址解析注意事项；移除当前入口中失效的规划目录链接。
- 文档检查：12 个 Markdown 文件的 70 个本地链接与锚点有效，代码围栏配对，环境示例中的 10 项变量均有说明；未运行应用构建或集成测试。
- 根目录添加官方英文全文 `LICENSE`，采用 PolyForm Noncommercial License 1.0.0；README 同步说明非商业授权与源码可用性质。

### 面向使用者的界面文案

- 首页、登录、任务列表、新建任务、方案审阅、执行结果与设置统一为简洁的产品中文；用户可见的 Goal/Run/Patch 改为方案、执行记录和代码变更，接口与存储字段不变。
- 删除重复的开发说明，把执行编号、镜像和语言工具信息收起到详情；保留版本起点、凭据权限、共享设置、结果不明时先核对及人工合并等必要提醒。
- 前端构建通过；浏览器验证首页、登录、任务创建校验、设置、执行报告与分支入口，1440px/390px 无横向溢出，设置关闭保留任务草稿。一键批准成功与执行结果不明场景仍只发送一次执行请求，未创建额外真实任务。

### 一次点击批准并执行

- 目标卡的“批准目标”改为“批准并执行”：批准成功后使用响应中的 revision/goal_version 提交一次 Run，并刷新执行记录；执行区保留手动重跑与失败恢复入口。
- 批准失败不提交 Run；批准已成功但执行提交失败或结果未知时明确区分提示并只读核对，不自动重发。快速重复点击、刷新或离开对话不会重复提交或触发迟到执行。
- 首页、工作台、目标卡、批准记录与操作文档同步更新。浏览器受控 API 场景覆盖一次点击成功、双击、刷新、批准冲突/未知结果、执行冲突/拒绝/未知结果、离开对话与移动端；这些场景没有创建真实模型 Run。
- 批准后仅保留时间线中的简洁“目标已批准”记录，删除重复成功提示框和冗余解释；实际执行状态在执行区显示。

### 显式修复分支交付

- 已完成且有非空 Patch 的 Run 可在网页中显式提交到 token 所属用户自己的 GitHub 仓库；固定基线克隆、校验 Patch 后，以默认 RepoPilot 身份创建唯一修复分支，不覆盖已有不同内容的分支或默认分支。
- 分支交付记录独立持久化，防止并发重复提交；未知结果可人工重试并核对同一 commit。页面提供分支及对比链接，创建 PR、审批和合并由用户在 GitHub 网页端完成，不自动执行。
- 模型工具路径约定明确要求相对路径，保留绝对路径与父目录遍历拒绝规则。
- 验证：独立 PostgreSQL/Redis 与真实 Docker 下后端 547 项通过，无跳过；路径提示调整后执行模块 51 项通过；正确性 lint（E4/E7/E9/F）及前端构建通过。完整 Ruff 检查仍有风格规则问题，不宣称全规则通过。
- 真实私有仓库验收完成：SSH clone 指定基线、真实模型 Run 的 baseline 退出 1 / final 退出 0、网页显式推送修复分支、重新 clone 已推送 commit 后仓库 7 项测试与独立 3,616 组闭区间组合验收通过。确认默认分支未移动，未创建 PR 或执行合并；桌面 1440px 与移动 390px 页面无横向溢出。

### 固定版本 Git 克隆

- Worker 不再通过 GitHub archive/codeload 下载源码，改为在可信控制面执行有界的真实 Git 克隆并检出完整固定 commit；执行工作区保留 `.git` 元数据，成果捕获与 Patch 基线明确排除该元数据。
- 已保存 SSH 私钥存在时显式使用 SSH，并固定校验 GitHub 官方主机密钥；否则使用临时 HTTPS credential helper 与已保存 API token。凭据不写入仓库 URL 或 Git 配置，不进入执行容器，且不自动授权网络 SSH key。
- Git 子进程隔离系统/全局配置、hooks、外部协议、递归 submodule、交互提示和继承的 Git 环境；克隆受时间、成员数、大小和进程组清理边界约束。默认提交身份为 `RepoPilot <repopilot@users.noreply.github.com>`。
- Worker 镜像显式安装 OpenSSH 客户端；HTTPS 与 SSH 认证环境也作为可信控制面 Git 操作的共享接口供分支交付使用。

### 新建对话页面调整

- 收紧页面顶端和表单留白，增加“固定来源 → 审阅与批准 → 执行审阅”的流程说明，重排来源卡片和按钮层级。
- 仓库、代码版本和 Issue 使用一致的标签与辅助说明；SHA 输入使用等宽字体。
- 将 GitHub 配置缺失改为卡片顶部的前置条件提示，保留设置入口及输入草稿；一般请求错误和结果不明提示仍独立显示，不自动重新提交。
- 修正来源说明：创建会读取 Issue 与有限源码上下文，不声称已经执行验证。
- 浏览器在 1119×1270 和 390×844 验证布局无横向溢出；设置关闭焦点返回、草稿保留、键盘校验及未知提交结果提示通过。故障交互使用受控 API fixture，未修改用户设置或创建真实任务。

### 自动 Python / Node 环境与 LSP

- Run 创建仅接受 `expected_revision` 与 `goal_version`，移除客户端镜像、准备命令和检查命令字段；执行页面只保留开始、取消和证据审阅。
- 系统自动识别 Python/Node 项目根、版本要求、包管理器与锁文件，准备独立 `.venv` / 前端依赖。支持自动获取兼容 Python、Node 20/22，以及项目声明的 npm/pnpm/Yarn 版本；锁文件不一致或依赖安装失败明确受阻。
- 标准 npm/Yarn workspaces 和 pnpm-workspace 项目继承根包管理器、锁文件与依赖安装，解析提升的依赖和 TypeScript SDK；独立项目仍保持各自环境。Shell 在子目录继承最近项目环境，LSP 使用只读工具链绝对路径，避免仓库 PATH 替换语言服务器运行时。
- 自动选择仓库已有 pytest/unittest 或前端 test/typecheck/build 入口，保存实际命令和子项目检查覆盖范围；没有检查入口不会伪造通过。
- 执行镜像提供隔离安装的 Pyright、Ruff、TypeScript、Vue、HTML/CSS/JSON 语言服务器；Worker 保持控制面，不在宿主或 Worker 中运行仓库代码。
- 新增真实 LSP 状态、诊断、hover、定义/类型定义/实现/引用、文档/工作区符号、调用层级、重命名、代码操作、格式化和安全跨文件应用工具。采用 stdio JSON-RPC，处理 capability、取消、UTF16 坐标与过期文件版本。
- Shell、准备和成果捕获前关闭语言服务器并严格清理后台进程；后续请求重建当前文件会话。修改计划校验全部文件版本、路径和冲突，异常回滚；不向模型开放任意服务端命令。
- 修复 Docker tmpfs 默认 noexec 导致自动下载的解释器/Node 无法运行的问题；保持只读 rootfs、nosuid/nodev、无宿主挂载和凭据隔离。沙箱内存上限为 4 GiB，累计模型输入预算调整为 2 MiB。
- 修复 TypeScript 初始语法服务器返回导入别名而不是语义定义的问题；正确处理 Vue/TypeScript 消息桥接及 CSS/JSON 验证配置。导入绑定的本地别名重命名与声明级跨文件重命名仍保持上游真实语义。
- 保留 Redis、现有数据和凭据；没有重建或替换用户运行中的部署。

**已执行的验证**：独立 PostgreSQL/Redis、真实 Docker 启用下完整回归 **561 项通过，无跳过**，包含 Python、TS/React/Vue、HTML/CSS/JSON、跨文件重命名、过期计划拒绝、npm workspace 跨包定位、自动 Python/Node 与 pnpm/Yarn 版本准备。`ruff --select E4,E7,E9,F`、前端构建及运行镜像/Worker 镜像构建通过。隔离 API/Worker/网页在桌面及移动尺寸完成无环境输入的创建、批准、执行和审阅；真实 Python LSP 定义/引用/诊断参与受控模型循环，自动 unittest baseline 失败、final 通过，网页下载 Patch 可应用到干净基线。此处模型与 GitHub HTTP 使用受控 transport，不宣称真实提供方全链验证。保留现有 SSH DSA 弃用警告和 Vite 大 chunk 提示。

### 文档

- 重写 README，集中说明当前能力、Docker 部署、配置、使用流程、安全边界、数据运维、本地开发和主要 API。
- 将重构过程、功能变更、历史测试结果及部署纠正记录迁入本文件。
- 明确区分当前说明、长期规划和历史证据，移除 README 中重复及相互矛盾的阶段性描述。
- 此次文档拆分不修改应用代码、数据库、凭据或运行中的部署。

## 2026-10-02

### 恢复 Redis 模型列表缓存

**修复**

- 纠正清库期间误移除 Redis 的操作：数据库重建授权不包含删除 Redis。
- 恢复 `ModelCache`、应用注入、启动连接检查、配置、依赖及锁文件。
- 恢复 Compose 中的 Redis 7、独立数据卷、AOF 和健康检查，以及 API 的 Redis 启动依赖。
- 保留原有 300 秒模型列表缓存，按端点与 API Key 隔离；缓存从空开始重新生成。
- 保留已完成的当前格式契约与 PostgreSQL 重建结果，不恢复旧业务数据，也不再次重置 PostgreSQL。

**验证**

- 独立 PostgreSQL/Redis 下 **470 项测试通过**，包含真实 Docker 场景。
- 真实 Redis、实际 API 与本地 HTTP 提供方 smoke 确认：缓存命中避免重复请求，凭据隔离有效，过期后重新读取，TTL 为 300 秒。
- API/Worker 镜像构建并部署成功；Redis PING 返回 PONG；API、网页登录正常，Worker 独占锁持有者为 1。
- 恢复前后 PostgreSQL 容器 ID 相同，确认没有再次重建数据库。

### 清理历史格式并重建数据库

**变更**

- `SourceSnapshot.repository_context` 改为必填，移除缺失上下文的历史快照兼容、Issue-only 提示及前端空值分支。
- GitHub 密钥仅接受完整、匹配的 Ed25519/OpenSSH 格式；移除 RSA/ECDSA、PEM 私钥和残缺密钥自动修复逻辑。
- Goal 响应只接受 JSON 对象，移除 Markdown 代码围栏剥离。
- 根据明确授权删除并重建工作台 PostgreSQL，清空模型/GitHub 设置、对话、Goal、Run 与日志；保留 `.env` 的访问密钥、数据库连接配置及加密主密钥。
- 不提供旧数据库或旧协议格式迁移。当前状态恢复、安全校验及上游当前协议支持继续保留。

**验证与范围纠正**

- 当时 **461 项测试通过**，前端与应用镜像构建通过。
- 重建后业务表记录均为 0，模型/GitHub 设置表各保留一行空默认配置；Worker 锁持有者为 1，网页登录和空工作台正常。
- 该阶段错误地同时移除了 Redis，并验证过无缓存的模型列表请求。此操作不在授权范围内，已经由后续 Redis 恢复纠正；该中间状态不是当前架构。

### 简化网页 Agent 执行闭环

**新增**

- 固定 commit 的仓库源码上下文：有界文件树和 blob 下载、Git hash 校验、项目约定与 Issue 路径选择、可见的遗漏和截断说明。
- Goal 批准之外的独立 Run 创建、详情、历史列表、取消和默认执行镜像 API。
- PostgreSQL Run/事件持久化、当前 Goal 与 revision 校验、同一任务活跃 Run 唯一约束及 worker token fencing。
- 通用 Python 3.12 / Node 22 开发镜像、每 Run 独占 Docker 工作区和基于可信基线的 Patch 捕获。
- 单一模型—工具循环，支持读取、固定文本搜索、带 hash 编辑、新建文件和 Shell；整批校验工具调用，限制时间、输入、轮次及事件预算。
- baseline/final 固定检查、报告、Diff、Patch/JSON 下载，以及轮询驱动的网页审阅界面。
- 顺序 Worker、PostgreSQL session advisory lock、显式取消、SIGTERM 停止和中断后容器清理。

**行为与安全边界**

- 批准 Goal 不自动执行；Run 每次从固定 commit 开始，不继承上一轮成果。
- 完成仅表示固定检查通过、成果捕获及清理成功，仍需人工审阅；无变更必须明确报告。
- 仅可信 Worker 挂载 Docker socket；Run 容器无宿主目录或控制面凭据，根文件系统只读、资源受限。
- 仅准备阶段可显式联网；模型循环前断网。取消和中断必须确认清理，不能提前宣布停止成功。
- 保留安全错误映射、会话与请求隔离，日志不保存内部思维链。
- 本次范围不包含 SSE、执行中反馈、成果继承或 PR；通过 D-021 将长期规划与当前交付门槛分开。

**修复**

- 修复只读 rootfs 下 Docker daemon 拒绝 `docker cp` 的实际问题，改用可信进程传输归档。
- 修复控制进程结束后的清理信号竞态，保留成果上限错误。
- 检查记录改为运行时持久化，并在取消或恢复时保留；截断事件保持检查字段结构。
- 保留无需 API Key 的模型端点支持。
- 修正可选 Worker 配置对未启用执行 profile 的影响，避免凭据插值阻止普通工作台启动。

**验证**

- 独立 PostgreSQL/Redis、UUID schema 和真实 Docker 下 **463 项测试通过，无跳过**。
- 覆盖来源限额/hash、Run 并发/版本/鉴权、工具批次协议、容器路径/进程/归档、可应用的二进制和权限 Patch，以及 Worker 互斥、锁丢失、取消、SIGTERM、SIGKILL 恢复。
- 前端 `vue-tsc + vite build`、runtime/worker 镜像构建及 Worker 镜像工具/导入 smoke 通过。
- 1440×900、390×844 浏览器完成创建、上下文审阅、批准后无 Run、显式启动、执行日志、baseline 退出 1、final 退出 0 和成果下载。
- 验证刷新重新认证后恢复持久历史、页面断开不取消、失败保留证据、未知 POST 不重发、409 保留草稿、读取失败保留 Patch，以及迟到请求不污染历史选择或其他任务。
- 页面无横向溢出、无组件控制台异常；受控故障请求和主动取消的网络读取不计为组件异常。

**真实模型验证边界**

- 使用**受控 GitHub 来源 + 已配置真实模型 + 真实 Docker**，真实模型轮不注入模型 HTTP transport。
- 模型自行读取约定和 `calc.py`，将 `a - b` 修复为 `a + b`；记录 25 条事件，baseline 退出 1，final 退出 0。
- 真实模型轮与受控模型轮均从网页下载 Patch/JSON，159 字节 Patch 在全新基线应用后通过同一固定检查。
- 这不等于真实 GitHub 下载全链验收，也不等于所有 Python/React/Vue 项目均已验收。
- 验收使用隔离服务，不修改用户设置或向 GitHub 写入；结束后清理隔离服务、容器和一次性脚本。

**已知检查结果**

- 当时完整 Ruff 仍报告导入、风格及宽异常边界规则；`E4/E7/E9/F` 检查通过，未宣称完整 lint 全绿。
- 保留 SSH DSA 弃用警告与 Vite 单 chunk 超过 500 kB 的提示，没有隐藏这些结果。

## 早期重构（原记录未标日期）

以下内容保留原 README 中的早期演进记录，不推测具体发布日期。

### 固定来源与 Goal 审批

- 建立 PostgreSQL 对话、不可变 Goal 版本和消息历史。
- 从固定 GitHub 仓库、完整 commit 与同仓库 Issue 创建来源快照；生成、反馈修改、重试和批准均复用快照。
- 加入 revision 冲突保护、生成 UUID、90 秒数据库租期、迟到结果拒绝及取消清理；修改即撤销旧批准。
- 该阶段批准仅确认目标，尚未启动执行；后续独立 Run 功能取代了界面中的“执行未接入”说明，历史消息不重写。

**历史验证**

- 独立 PostgreSQL/Redis 下 **240 项后端测试通过，无跳过**；前端构建通过。
- 对固定私有仓库 commit/Issue 使用真实 GitHub 和已配置模型，完成 v1、反馈修订、v2 与批准；刷新登录、API 重启后历史及批准仍在。
- 未运行该仓库代码、注册 SSH key 或写入远端；该记录只证明来源与 Goal 链路。
- 补充覆盖列表分页、长标题、409 草稿保留、失败历史保留、迟到读取、统计错误、登录会话竞态、移动导航与焦点返回。

### GitHub 设置与显式 SSH 授权分离

- 将保存 token 与向 GitHub 注册公钥拆成独立操作；保存只做本地加密持久化，不自动访问或写入 GitHub。
- 增加已保存状态摘要、凭据更换/取消、结果不明时显式重读、忙碌关闭守卫及敏感错误脱敏。
- 采用稳定 Fernet 主密钥加密 token 和私钥；可选 SSH 授权失败不影响已保存 token。
- 早期对多种已有 SSH 密钥格式的复用支持，已在当前格式清理中移除。

**历史验证**

- 当时 **245 项后端测试通过**，覆盖保存零外部请求、授权不修改凭据、配置缺失及上游失败。
- 桌面/手机使用受控 fixture 验证配置摘要、草稿、焦点和忙碌状态；未修改用户凭据或注册真实 GitHub 公钥。

### 工作台界面与设置

- 统一首页、访问密钥登录、工作台、导航与设置弹窗，采用 Vue / TypeScript、Naive UI 和官方 Lucide Vue。
- 集中管理主题，保留响应式布局、键盘焦点限制/返回、内存认证及异步会话隔离。
- 模型配置支持端点/API Key、模型列表、选择与保存；更换端点不复用旧密钥，旧请求不能覆盖新状态。
- 引入 FastAPI、PostgreSQL 持久化及 Redis 模型列表缓存，建立 Docker API/前端/Nginx 部署。

**历史验证**

- 前端构建及受控多尺寸浏览器 smoke 覆盖认证、路由、模型列表、设置切换、忙碌守卫、焦点与溢出。
- 曾仅重建前端容器，验证 Nginx 登录和设置只读查询；此操作不证明当时后端执行功能已经部署。
- 更早的后端/四服务启动、Redis 缓存和重启读取验证，只代表当时基础设置功能可用，不证明真实模型执行或 GitHub 写入能力。

### 从零重构基线

- 不继续沿用旧项目架构，将旧仓库与参考实现放入忽略的 `reference/`，不作为应用代码或导入来源。
- 保留并整理根目录 Python/Conda/pip/uv 环境和依赖文件，建立分层目录、产品边界、实施路线与决策记录。
- 历史 `uv lock --check` 通过仅证明当时声明与锁文件一致，不代表任务执行能力完成。
