# V10 HTTP 接口清单（前端对接）

本页是 V10 的 HTTP 契约入口，旧版 `LIBRARY_API.md`、`DASHBOARD.md`、
`SOURCE_SYNC.md` 等仅用于历史回溯。项目生成的 `/docs`（Swagger）
和 `/openapi.json` 提供实时参数定义；按 works、series、authors、
tags、stats、media、sync、resources、compression、auth、health 分组。
Swagger 的 Authorize 使用 `X-API-Key`。健康检查之外的业务路由全部需要
该请求头。不要把 API key 放进 URL、构建产物或公开日志。

## 资料库：独立作品与合集

| 方法和路径 | 主要参数 / 结果 |
| --- | --- |
| GET /api/library/works | 必填 kind=novel/illust/manga/ugoira；before_id、limit、q、author_id、tag、tag_id、status；只返回独立作品 |
| GET /api/library/series | 必填 kind=novel/manga；before_id、limit、q、author_id；只返回合集 |
| GET /api/library/series/{kind}/{pixiv_id} | 章节列表，包括未归档成员；after_order、after_work_id、limit |
| GET /api/library/works/{kind}/{pixiv_id} | 作品详情；可选 version；默认当前版本 |
| GET /api/library/works/{kind}/{pixiv_id}/history | before_version、limit；历史版本列表 |
| GET /api/library/novels/{pixiv_id}/body | 可选 version；text/plain 正文，不是 JSON |
| GET /api/library/authors | before_id、limit、q；作者信息、本地头像地址、作品及合集分类数量 |
| GET /api/library/authors/{author_id} | 作者详情 |
| GET /api/library/authors/{author_id}/avatar | 本地头像二进制 |
| GET /api/library/tags | after_id、limit、q；名称、译名及本地作品数量 |
| GET /api/library/stats | 资料库概览；冷缓存返回 503 + Retry-After |
| GET /api/library/stats/storage | 文件登记数量与原始逻辑字节；非真实磁盘占用量，冷缓存同上 |
| GET / HEAD /media/{kind}/{pixiv_id}/versions/{version_no}/{file_id} | 登记媒体，支持单字节范围，按需解码 |

### ID 和分页

- 列表的 `kind` 是实际作品类型。详情、历史与媒体 URL 的 `kind`
  是身份命名空间，仅为 novel 或 illust；漫画、动图也使用 illust。
  合集的 kind 则为 novel 或 manga。不要将三者混淆。
- `pixiv_id`、`author_id` 为远端字符串 ID；`id`、`file_id`
  为本地整数键。作品列表 `id` 不可替代详情的 `pixiv_id`。
- 作品、合集、作者、标签、版本列表统一返回
  `{"items": [...], "next_cursor": ...}`；末页 cursor 为 null。
  作品/合集使用 before_id，作者使用字符串 before_id，标签使用 after_id，
  版本使用 before_version。改变筛选条件后从第一页重新请求。
- 合集详情的 `chapters` 和 `next_cursor` 在详情对象内；
  将 after_work_id 与非 null 的 after_order 一起传回，未知章节顺序时
  只传 after_work_id。未归档章节的 work_id 可能为 null。
- 作品列表 numeric q 精确匹配 Pixiv ID；文本匹配标题、简介、作者和标签，
  不查询小说正文。分类、独立作品与合集筛选仍有效。
- 封面使用 `cover_url`；正文单独获取。详情的 files 包含 page_index、
  file_type、filename、size_bytes、sha256、download_url。不要拼接真实
  磁盘路径，也不要直接请求 JXL 或原始归档目录。
- 所有二进制/正文 URL 同样要求鉴权。Web 前端应通过自己的同源
  已鉴权代理转发 X-API-Key，媒体要保留 Range、206、416、Content-Range、
  Content-Type、Content-Length 等；不能用 query string 传 key。
  当前后端未部署跨域/会话式登录或 WebSocket 解压服务。
- 403 代表资源当前不可读；404 代表未找到；503 代表准备中、忙或不可用，
  遵守 Retry-After（若有）。不要在前端将其全部解释为作品删除。
  注册版本下的旧图片压缩状态对读取透明，关闭详情无需重新编码。

## 同步控制和作者开关

| 方法和路径 | 行为 |
| --- | --- |
| GET /api/auth/check | API key 校验，无远端 I/O |
| GET /api/monitor | 实际执行账号、实时任务、各队列前 30 条及近期记录（limit 1–100） |
| GET /api/sync/status | 同步/压缩队列、挂载、开关、辅助账号数量、间接图片放行原因 |
| POST /api/sync/pause | 暂停新同步/归档消费，正在进行的工作按现有安全边界收尾 |
| POST /api/sync/resume | 恢复同步；配置禁用、挂载不合格或远端保护暂停时 409 |
| POST /api/sync/remote/acknowledge | 人工确认远端暂停已处理后撤销本地标记；必须先暂停同步、等待任务收尾；不清冷却、不恢复同步 |
| GET /api/sync/authors/{author_id} | 当前作者本地订阅策略 |
| PATCH /api/sync/authors/{author_id}/{restrict} | 修改作者本地订阅策略 |

同步状态与监控新增 `remote_requests`（state、reason、shared_cooldown_ms、
account_cooldown_ms、cooldown_ms）、`sync_state` 和 `sync_pause_reason`。
状态区分 running、user_paused、rate_limited、auth_cooldown、auth_failed、
challenge_paused、remote_paused、remote_unavailable 和 disabled。账号冷却
由各自 Redis TTL 与辅助账号运行时退避共同计算；未知主账号状态返回 null。
全局保护暂停时停止新远端任务，压缩继续独立运行。临时认证冷却不触发全局
永久暂停；真实主账号凭证或身份错误仍安全暂停。

仅在通过官方方式处理远端验证并确认限制解除后，操作员可以提交：
```json
{"reason":"challenge","reviewed":true}
```
到 `POST /api/sync/remote/acknowledge`。reason 必须匹配当前本地暂停
原因（challenge 或 operator_pause）。此 API 不发起远端请求，不清除
共享或账号冷却，不自动恢复同步，不会绕过网站验证。操作员需另行调用
sync/resume。当前原因不符、同步未暂停或在途任务未收尾均返回 409。

GET author sync 返回 author_id 以及 subscriptions 数组，每条包含
restrict_mode、enabled、include_novel、include_illust、editable、
related_discovery_state。仅在 editable=true 时修改现有订阅。
PATCH 接受任意非空的三个布尔字段子集：
```json
{"enabled": true, "include_novel": true, "include_illust": false}
```
返回更新后的该条策略；未传字段不变。新建仅允许 public、已登记作者；
默认禁用、小说开启、图片关闭，不触发新的关系探索。已有 private
记录允许编辑，但作者扫描仍只读取公开作品与公开收藏。无订阅时 GET
返回空数组。正在扫描的作者返回 409，前端可稍后重试；404 为未知作者，
422 为无效参数。修改只写本地订阅，不调用 Pixiv，也不改变全局暂停、
压缩放行和作者来源。实际改变策略后从头重扫（不重新下载完整归档），
已完成首次关系探索不重置。

**范围**：开关控制随后作者订阅扫描的入队策略，不撤销已入队任务；
主账号主动收藏、独立合集订阅、资源复查等独立来源继续按自身规则处理。
开启图片也必须满足磁盘和间接关注图片压缩门槛。关闭同步开关不删除作品。

## 失效资源与压缩

| 方法和路径 | 行为 |
| --- | --- |
| GET /api/resources | limit、offset、mode=remote/local；返回 items、next_offset |
| POST /api/resources/requeue | limit(1–100)、mode、after_kind、after_id；返回 outcome、queued、duplicate、scanned、next_cursor；不能假定每批都成功 |
| POST /api/resources/repair/{kind}/{pixiv_id} | 当前版本显式修复；kind=novel/illust |
| GET /api/compression/status | normal、backfill、running、delayed、failed、paused |
| POST /api/compression/pause | 暂停压缩消费，不清任务 |
| POST /api/compression/resume | 恢复压缩；需配置开启 |
| GET /api/compression/audit | after_id、limit(1–32)，只读有界完整性审计 |
| GET /api/compression/failures | cursor、count；挂起失败 |
| POST /api/compression/failures/{file_id}/retry | 重试挂起文件 |

资源再入队依赖全局同步状态、账号证据及队列容量；不要循环提交 busy、
paused 或 full 的批次。辅助账号由后端自动选择，不允许前端绕过主账号
权限判定或强制指定账号。压缩状态和同步状态是两个独立控制组。

## 健康与废弃功能

GET /health/live 和 GET /health/ready 不需要 API key。Ready 会检查
数据库 schema、Redis 与挂载；冷统计缓存不阻塞健康检查。
不再挂载旧版总览混合浏览、同步来源、作者关系、AI 处理、账号迁移、
收藏/关注写入和媒体任务接口。不存在向 Pixiv 写收藏/关注的 V10 API。
MCP 独立遗留代码未改造，不属于本 HTTP 契约。

上述接口尚未与旧前端联调，不要直接启动生产切换。

### 调度状态（生产者 / 消费者）

`GET /api/sync/status` 和 `GET /api/monitor` 增加
`producer: {runnable,high,low,draining,idle}` 以及
`public_queue: {queued,running,delayed,capacity}`（无辅助账号时为 null）。
这些是附加字段，旧前端仍可读取原有队列状态。公共任务是作者资料及
符合条件的增量作者扫描，不是作品归档队列。高水位暂停发现，低水位恢复；
延迟任务计入队列容量但不计入 runnable。
