# Amore Library — 阶段一管理台

本阶段不引入新的 Docker 容器、MQ、MySQL 表或 AI 推理执行器。
前端采用 Vue 3 / Vite，构建后的静态资源仍由 FastAPI 同源提供，支持现有 schema v9。
本分支继承原 feat/library-dashboard-phase1 的完整历史，未合并到生产分支。

## 部署

在已有 Compose 项目目录中先保存 .env、docker-compose.override.yml、数据目录与数据库备份。
保留当前 Host 网络、外部 MySQL/Redis、日志目录和数据挂载。
建议先在独立测试环境验证，不要同时启动两个连接同一生产队列的实例。

    git fetch origin
    git status -sb
    git switch --track origin/pixiv-cache-web
    docker compose config --quiet
    docker compose up -d --build --no-deps api

如果已有同名本地分支，使用 git switch pixiv-cache-web 后 git pull --ff-only。
Host 网络使用 http://服务器地址:8000/dashboard；普通 Bridge 部署按实际发布端口访问。
旧容器的请求限流配置保持不变。

## 功能

- 概览：作品、作者、合集、容量、MySQL/Redis、schema、现有 worker 和队列状态。
- 作品库：本地标题/正文搜索、类型筛选、分页、作者/合集跳转、详情、历史版本、完整性、手动刷新归档。
- 作者、合集、作者关系、同步源状态与启停、手动同步。
- 归档/媒体队列分页、状态过滤、终态任务重新投递。
- 结构化日志：固定组件、级别筛选；仅展示最近 256 KiB 中最多 100 条白名单字段。
- AI：标注/音频模式独立保存，默认 manual；单页批量选择可访问且已有本地正文的小说，登记/取消标注与音频请求，绑定当前版本号和版本 token。

## 鉴权

仅 GET /dashboard、/dashboard/、/dashboard/app.js、/dashboard/style.css 允许未登录读取静态壳。
全部 API（除已有健康接口）继续验证 X-API-Key，前端不内置密钥、不写 localStorage 或 sessionStorage。
刷新页面或退出需重新输入 API Key。HTML/日志/作品均使用文本节点而非不可信 HTML。
本阶段不提供完整的用户会话、HTTPS、音频 Range 鉴权或多用户权限；仅可信内网或 TLS 反向代理使用。
现有 Swagger 和 API 鉴权行为不变。

## AI 阶段边界

请求登记状态 waiting_for_executor 并非运行中的任务；不会调用 LLM/Drama3、不会自动扫描所有章节。
automatic 设置只保存意图，不启动自动处理，界面明确显示调度器未接入。
AI 设置和登记清单使用 Redis 键 pixiv:dashboard:ai:modes / pixiv:dashboard:ai:requests；
去重键为作品 ID + 版本号 + 动作，单次最多 100 项，清单最多 2000 项。
Redis 数据持久性取决于外部 Redis 配置，建议开启持久化并备份。
下一阶段引入 MySQL 持久化任务账本并显式迁移这些登记；执行前重新检查版本 token、访问状态及正文。
自动音频必须等标注完成；模式切换不自动取消手动登记，也不意味着已开始推理。
计划服务探测周期 300 秒，真正的 LLM /v1/models、ComfyUI /system_stats、节点及资源检查属于下一阶段后台调度器。
不更改原始正文、原归档表、请求限流器或任务重试行为。

## MQ 决策

原归档、同步、媒体队列已使用 Redis Streams、消费组和延迟重试。
阶段一不增加 RabbitMQ/Kafka/RocketMQ 等依赖。AI 执行阶段优先复用队列模式；
如需要独立跨服务消费者或可靠事件分发，再通过 broker adapter 引入现有 MQ，
以 MySQL 事务 outbox、幂等处理和可重放事件解决双写问题。

## 验收

1. 访问 /dashboard，未输入 Key 不显示资料；未鉴权 GET /api/library/stats 应返回 401（有效服务端 Key 时）。
2. 登录后检查概览、作品搜索、作者/合集筛选、任务分页及日志。
3. 选择本地小说，登记打标与音频；重复登记应返回 duplicate，取消后可重新登记。
4. 确认默认 manual；切换并保存 automatic 后重新打开页面应保留配置，但无推理调用。
5. 确认原归档、同步、媒体、完整性 Worker 持续运行；原有 Pixiv 限流配置不变。


## Vue 3 构建与队列中心

Dockerfile 使用 Node 22 多阶段构建，无额外运行容器。生产仍访问 /dashboard。
本地直接运行 Python 时，先在仓库根目录执行：

    npm --prefix frontend install
    npm --prefix frontend run build

开发模式：启动后端 8000 端口，再执行 npm --prefix frontend run dev（Vite 默认 5173，同源代理 /api）。
源码位于 frontend/src，生成的 app/web/app.js 不应手工编辑。当前尚无提交的 npm lockfile，依赖解析需在 CI 验证后锁定。

队列中心将同步源扫描和作品归档分开。GET /api/dashboard/queues/sync 按 Redis SCAN 游标分批读取现存任务哈希（含升级前尚未过期的记录），状态筛选支持 queued/running/succeeded/failed。
这是非快照、非全局排序、非精确总数的查询；每次最多五次 SCAN，某一批为空可继续翻页；首页每 10 秒刷新，可关闭。
GET /api/dashboard/queues/archive 复用归档状态索引和分页，按作品命名空间从 MySQL 批量关联标题、作者、来源。
新发现的作品沿用已有响应里的标题、作者作为可选任务显示字段；本地数据库优先。旧任务或上游未返回元数据时显示 Pixiv ID 和已知来源，绝不额外请求 Pixiv。
同步任务 succeeded 只表示本次扫描任务结束，complete=false 表示尚有续扫；归档 succeeded 才表示该归档任务成功。
成功/失败任务的查询范围受现有 Redis TTL 限制（默认 7 天）；永久归档结果使用作品库。队列中心不会暂停、取消或消费原任务，不修改限流、调度、重试、DDL 或 AI 执行器。
