# Pixiv Cache Backend V10

**开发分支，暂未批准生产切换。** 旧版服务已退出本分支的运行入口，原来的
`codex/mcp-server` 分支保持原样。V10 不兼容旧数据库或旧版前端 API。

本项目用于本地资料库归档：独立作品和合集分别浏览，小说正文从版本文件读取，
图片按需无损像素压缩、原图首图保留，作者信息独立维护，支持同步与压缩分别暂停。
MySQL 存元数据；Redis 存任务及调度状态。同步读取 Pixiv，不替账号新建收藏或关注。

## 项目结构

| 目录 | 职责 |
| --- | --- |
| `app/api` | HTTP 参数、鉴权、资料库、控制与媒体流式读取 |
| `app/services` | 归档、同步、压缩、修复、资料库业务编排 |
| `app/repositories` | V10 SQL 查询与持久化 |
| `app/models/v10.py` | V10 ORM |
| `app/queues`、`app/workers` | Redis 队列、任务调度与消费 |
| `app/clients`、`app/storage` | Pixiv 读取适配器、文件存储与媒体 |
| `app/core/v10_config.py` | 唯一生产配置入口 |
| `app/v10_boot.py` | 生产依赖组装 |
| `app/v10_app.py` | ASGI 应用生命周期与路由组装 |

## 安全准备（不启动服务）

1. 使用 [V10 部署准备说明](docs/V10_DEPLOYMENT.md)，确认新的 MySQL 库、
   空的非 0 号 Redis 库与归档挂载点。迁移已完成的数据库**不要重复执行 DDL**。
   新安装 SQL 是 [sql/schema_v10.sql](sql/schema_v10.sql)。应用不会自动建表或迁移。
2. 复制 `.env.v10.example` 为 `.env.v10`，权限设为 0600，填自己的配置。
   默认关闭同步、压缩、原图回收及间接关注图片。其他性能参数不填就会使用默认值。
3. 可选离线配置校验（需安装项目 Python 依赖，不连接数据库、Redis 或 Pixiv）：

   ```sh
   python -m scripts.check_v10_config
   ```

4. 构建镜像（不启动容器）：

   ```sh
   docker compose -f docker-compose.v10.yml build api
   ```

**现在不要启动生产服务。** 后续须先完成真实 MySQL、Redis、JPEG XL、归档读取、
前端联调及用户确认。显式指定 Compose 文件，避免服务器的旧
`docker-compose.override.yml` 被自动合并。默认 Dockerfile/Compose 同样指向 V10，
但仍推荐显式选择。不要删除旧库、Redis 或归档原文件。

## API

除健康检查外，数据与控制接口使用 `X-API-Key` 请求头。
主要路径包括：

- `GET /api/auth/check`：只验证 API key，无外部 I/O
- `GET /api/library/works`、`/api/library/series`：独立作品与合集
- `GET /api/library/authors`、`/api/library/tags`：作者和标签
- `GET /api/library/stats`、`/api/library/stats/storage`：资料库统计
- `GET /api/library/novels/{pixiv_id}/body`：小说正文
- `GET/HEAD /media/{kind}/{pixiv_id}/versions/{version_no}/{file_id}`：登记的媒体及单字节范围
- `GET /api/sync/status`、`POST /api/sync/pause`、`POST /api/sync/resume`
- `GET /api/sync/authors/{author_id}`、`PATCH /api/sync/authors/{author_id}/{restrict}`：本地作者订阅开关
- `GET /api/compression/status`、压缩暂停、恢复、审计及失败重试
- `GET /api/resources`、失效资源再入队及当前版本修复

完整接口及前端对接说明见 [V10_API.md](docs/V10_API.md)，
部署限制和发布条件见 [V10_DEPLOYMENT.md](docs/V10_DEPLOYMENT.md)。
每阶段进度和测试见 [V10_REFACTOR.md](docs/V10_REFACTOR.md)。

## 历史兼容边界

V9 的 ORM、HTTP 入口、同步来源、账号迁移、媒体任务、备份和运行脚本已从
V10 开发分支移除；旧 SQL 与旧文档暂留作迁移追溯，不是 V10 操作指南。
共享客户端只读（App SDK 仅允许 OAuth 续签的 POST），限流器必须显式注入 Redis。
归档写入绑定 V10 工作锁与队列租约，不使用旧备份冻结机制。
MCP 源码与独立 MCP 镜像保持原样，但它仍面向旧 HTTP 契约，不能把它当作
已经完成的 V10 MCP 集成。

历史版本可在 Git 的 V9/MCP 分支及提交记录中查阅。
