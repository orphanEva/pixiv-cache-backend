-- Fresh installation ONLY. MySQL 8.0.22+. No DROP/ALTER, no legacy upgrades.
-- Run once in a new database. Never point V9 application at this database.
CREATE DATABASE pixiv_archive_v2 CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE pixiv_archive_v2;
CREATE TABLE schema_version (
 id TINYINT UNSIGNED NOT NULL PRIMARY KEY COMMENT '固定主键，仅允许为1' CHECK(id=1),
 version INT UNSIGNED NOT NULL COMMENT '当前数据库结构版本号',
 applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '本结构版本初始化或升级完成时间'
) ENGINE=InnoDB COMMENT='数据库结构版本标记，用于阻止不兼容的应用访问';
CREATE TABLE authors (
 id VARCHAR(32) NOT NULL PRIMARY KEY COMMENT 'Pixiv作者ID（非本地自增ID）',
 name VARCHAR(128) NOT NULL DEFAULT '' COMMENT '作者显示名称，未知时为空字符串',
 account VARCHAR(128) NULL COMMENT 'Pixiv账号名称，未知时为空',
 avatar_path VARCHAR(1000) NULL COMMENT '作者头像本地文件路径',
 description TEXT NULL COMMENT '作者个人简介',
 discovery_type ENUM('direct_follow','direct_bookmark','related_follow','related_bookmark','legacy_unknown') NOT NULL DEFAULT 'legacy_unknown' COMMENT '作者发现来源：直接关注、直接收藏、间接关注、间接收藏或旧数据来源未知',
 local_illust_count BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本地已归档插画作品数，不是图片张数',
 local_manga_count BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本地已归档漫画作品数',
 local_ugoira_count BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本地已归档动图作品数',
 local_novel_count BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本地已归档小说作品数',
 local_novel_series_count BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本地记录的小说合集数',
 local_manga_series_count BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本地记录的漫画合集数',
 created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '作者记录首次入库时间',
 updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '作者记录最后更新时间',
 KEY idx_author_name(name)
) ENGINE=InnoDB COMMENT='Pixiv作者基础信息及本地归档作品分类统计';
CREATE TABLE works (
 id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY COMMENT '作品本地自增主键',
 pixiv_id VARCHAR(32) NOT NULL COMMENT 'Pixiv远端作品ID，与work_kind组成业务唯一键',
 work_kind ENUM('illust','novel') NOT NULL COMMENT '作品ID命名空间：novel为小说，illust为插画漫画动图',
 type ENUM('illust','manga','ugoira','novel') NOT NULL COMMENT '作品实际分类：插画、漫画、动图或小说',
 status ENUM('active','deleted','private','unavailable','auth_required','error') NOT NULL DEFAULT 'active' COMMENT '当前远端可访问状态：正常、删除、私密、不可用、需认证或错误',
 status_reason VARCHAR(1000) COMMENT '作品不可访问或异常的原因说明',
 x_restrict TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'Pixiv内容限制等级',
 is_ai BOOLEAN NOT NULL DEFAULT FALSE COMMENT 'Pixiv是否标记为AI生成作品',
 title VARCHAR(255) NOT NULL COMMENT '当前作品标题',
 caption TEXT COMMENT '当前作品简介或说明',
 author_id VARCHAR(32) NOT NULL COMMENT '实际创作者的Pixiv ID，关联authors.id',
 page_count INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '作品页数或素材页数',
 remote_create_at DATETIME COMMENT 'Pixiv作品创建时间，按UTC约定',
 remote_update_at DATETIME COMMENT 'Pixiv作品最后更新时间，按UTC约定，可为空',
 version_token CHAR(64) NOT NULL COMMENT '当前版本内容指纹SHA-256',
 current_version_no INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '当前生效的本地归档版本号，关联work_versions的version_num',
 next_recheck_at DATETIME COMMENT '允许下次远端状态复查的时间',
 last_checked_at DATETIME COMMENT '最近一次成功检查远端状态的时间',
 created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '作品首次归档入库时间',
 updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '作品记录最后更新时间',
 UNIQUE KEY uk_work_pixiv(work_kind,pixiv_id),
 KEY idx_work_recheck(status,next_recheck_at,last_checked_at),
 KEY idx_work_type_status(type,status),
 KEY idx_work_author(author_id,type,id),
 KEY idx_work_remote_update(remote_update_at),
 KEY idx_work_browse(type,created_at,id),
 CONSTRAINT fk_work_author FOREIGN KEY(author_id) REFERENCES authors(id),
 CONSTRAINT chk_work_kind CHECK((work_kind='novel' AND type='novel') OR (work_kind='illust' AND type IN('illust','manga','ugoira')))
) ENGINE=InnoDB COMMENT='作品基本元数据与当前生效版本，不存正文、原始JSON及作者名称';
CREATE TABLE work_versions (
 id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY COMMENT '本地版本主键，迁移时保留原history_id',
 work_id BIGINT UNSIGNED NOT NULL COMMENT '关联作品本地主键works.id',
 version_num INT UNSIGNED NOT NULL COMMENT '该作品的本地归档版本号',
 version_token CHAR(64) NOT NULL COMMENT '该版本内容指纹SHA-256',
 title VARCHAR(255) NOT NULL COMMENT '该版本作品标题快照',
 caption TEXT COMMENT '该版本作品简介快照',
 tags_snapshot JSON COMMENT '该版本标签快照JSON',
 remote_update_at DATETIME COMMENT '该版本对应的Pixiv更新时间，按UTC约定',
 storage_path VARCHAR(1000) NOT NULL COMMENT '该版本归档目录的本地绝对路径',
 archived_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '该版本完成归档的时间',
 UNIQUE KEY uk_work_version(work_id,version_num),
 CONSTRAINT fk_version_work FOREIGN KEY(work_id) REFERENCES works(id) ON DELETE CASCADE
) ENGINE=InnoDB COMMENT='作品全部不可变归档版本，包括当前生效版本';
CREATE TABLE work_version_files (
 id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY COMMENT '文件记录本地自增主键',
 version_id BIGINT UNSIGNED NOT NULL COMMENT '关联作品版本主键work_versions.id',
 page_index INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '作品页码或文件逻辑序号，从0开始',
 file_type ENUM('image','video','ugoira_zip','ugoira_meta','ugoira_mp4','novel_txt','cover') NOT NULL COMMENT '归档文件类型：图片、视频、动图ZIP、动图元数据、动图MP4、小说正文或封面',
 file_path VARCHAR(1000) NOT NULL COMMENT '相对于work_versions.storage_path的POSIX文件路径',
 file_size BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '原归档文件大小，单位字节',
 file_hash CHAR(64) COMMENT '原归档文件内容SHA-256，可为空',
 created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '文件记录首次入库时间',
 UNIQUE KEY uk_version_file(version_id,page_index,file_type),
 CONSTRAINT fk_file_version FOREIGN KEY(version_id) REFERENCES work_versions(id) ON DELETE CASCADE
) ENGINE=InnoDB COMMENT='所有作品版本统一文件索引，不重复建立当前文件索引';
CREATE TABLE series (
 id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY COMMENT '合集本地自增主键',
 pixiv_id VARCHAR(32) NOT NULL COMMENT 'Pixiv远端合集ID，与type组成业务唯一键',
 type ENUM('novel','manga') NOT NULL COMMENT '合集类型：小说或漫画',
 title VARCHAR(255) NOT NULL COMMENT '合集标题',
 caption TEXT COMMENT '合集简介',
 author_id VARCHAR(32) NOT NULL COMMENT '合集作者Pixiv ID，关联authors.id',
 published_total INT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'Pixiv公布的合集已发布作品总数',
 is_completed BOOLEAN NOT NULL DEFAULT FALSE COMMENT '合集是否已完结',
 created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '合集首次入库时间',
 updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '合集记录最后更新时间',
 UNIQUE KEY uk_series_pixiv(type,pixiv_id),
 KEY idx_series_author(author_id,type,id),
 CONSTRAINT fk_series_author FOREIGN KEY(author_id) REFERENCES authors(id)
) ENGINE=InnoDB COMMENT='Pixiv小说合集及漫画合集的基本元数据';
CREATE TABLE series_members (
 series_id BIGINT UNSIGNED NOT NULL COMMENT '所属合集本地ID，关联series.id',
 pixiv_work_id VARCHAR(32) NOT NULL COMMENT '章节远端Pixiv作品ID，未归档时也可保存',
 work_id BIGINT UNSIGNED NULL COMMENT '关联本地作品ID works.id，未归档时允许为空',
 series_order INT UNSIGNED COMMENT '该章节在合集中的顺序，未知时为空',
 status ENUM('discovered','queued','archived','failed') NOT NULL DEFAULT 'discovered' COMMENT '章节归档状态：已发现、已排队、已归档或失败',
 last_error VARCHAR(1000) COMMENT '最近一次章节归档异常说明',
 discovered_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '章节首次发现时间',
 updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '章节记录最后更新时间',
 PRIMARY KEY(series_id,pixiv_work_id),
 KEY idx_member_work(work_id),
 KEY idx_member_position(series_id,series_order,pixiv_work_id),
 KEY idx_member_status(series_id,status),
 CONSTRAINT fk_member_series FOREIGN KEY(series_id) REFERENCES series(id) ON DELETE CASCADE,
 CONSTRAINT fk_member_work FOREIGN KEY(work_id) REFERENCES works(id) ON DELETE SET NULL
) ENGINE=InnoDB COMMENT='合集成员、章节顺序与归档进度，支持尚未下载的章节';
CREATE TABLE tags (
 id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY COMMENT '标签本地自增主键',
 name VARCHAR(128) NOT NULL COMMENT 'Pixiv原始标签名称，唯一',
 translated_name VARCHAR(128) COMMENT 'Pixiv提供的标签翻译名称',
 UNIQUE KEY uk_tag_name(name)
) ENGINE=InnoDB COMMENT='统一作品标签字典';
CREATE TABLE work_tag_relation (
 work_id BIGINT UNSIGNED NOT NULL COMMENT '关联本地作品ID works.id',
 tag_id INT UNSIGNED NOT NULL COMMENT '关联本地标签ID tags.id',
 PRIMARY KEY(work_id,tag_id),
 KEY idx_tag_work(tag_id,work_id),
 CONSTRAINT fk_tagrel_work FOREIGN KEY(work_id) REFERENCES works(id) ON DELETE CASCADE,
 CONSTRAINT fk_tagrel_tag FOREIGN KEY(tag_id) REFERENCES tags(id) ON DELETE CASCADE
) ENGINE=InnoDB COMMENT='当前作品与标签的多对多关系，历史标签快照保存在版本表';
CREATE TABLE sync_subscriptions (
 id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY COMMENT '同步订阅本地自增主键，迁移保留原同步源ID',
 type ENUM('author','bookmarks','novel_series','manga_series','followed_series','followed_authors','watchlist') NOT NULL COMMENT '订阅类型：作者、收藏、小说合集、漫画合集、追更合集、关注作者；watchlist暂兼容旧追更数据',
 target_id VARCHAR(32) NOT NULL COMMENT '订阅目标的远端ID或self，旧watchlist使用novel',
 restrict_mode ENUM('public','private') NOT NULL DEFAULT 'public' COMMENT '收藏或关注的公开/私密访问范围',
 include_illust BOOLEAN NOT NULL DEFAULT TRUE COMMENT '是否同步插画、漫画及动图',
 include_novel BOOLEAN NOT NULL DEFAULT TRUE COMMENT '是否同步小说',
 expand_series BOOLEAN NOT NULL DEFAULT FALSE COMMENT '收藏同步时是否自动展开所属合集',
 enabled BOOLEAN NOT NULL DEFAULT TRUE COMMENT '是否启用该订阅的自动同步',
 interval_seconds INT UNSIGNED NOT NULL DEFAULT 21600 COMMENT '自动同步周期，单位秒',
 frontier_json JSON COMMENT '上次成功完整同步的增量边界JSON',
 account_id VARCHAR(32) COMMENT 'self来源或分页游标所属的已验证Pixiv账号ID',
 scan_state_json JSON COMMENT '未完成扫描的分页游标和断点状态JSON',
 related_discovery_state ENUM('not_requested','pending','completed','legacy_unknown') NOT NULL DEFAULT 'not_requested' COMMENT '首次主动关注触发的关系探索状态：未请求、待执行、已完成或旧记录未知',
 related_discovery_completed_at DATETIME NULL COMMENT '首次关注触发的关系探索完成时间',
 next_run_at DATETIME COMMENT '下一次计划同步时间',
 last_run_at DATETIME COMMENT '最近一次开始执行同步的时间',
 last_success_at DATETIME COMMENT '最近一次成功同步时间',
 last_error VARCHAR(1000) COMMENT '最近一次同步错误摘要',
 created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '订阅首次入库时间，用于限制每日新发现作者等逻辑',
 updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '同步订阅记录最后更新时间',
 UNIQUE KEY uk_subscription_identity(type,target_id,restrict_mode),
 KEY idx_subscription_due(enabled,next_run_at),
 CONSTRAINT chk_discovery_complete CHECK(related_discovery_state <> 'completed' OR related_discovery_completed_at IS NOT NULL)
) ENGINE=InnoDB COMMENT='作者、收藏、合集及关注订阅的采集策略、同步游标和调度状态';
CREATE TABLE pixiv_resource_status (
 resource_type VARCHAR(20) NOT NULL COMMENT '远端资源类别：作者、小说、插画或合集等',
 resource_id VARCHAR(32) NOT NULL COMMENT '远端Pixiv资源ID，不是本地自增主键',
 scope VARCHAR(64) NOT NULL COMMENT '本次资源状态观察所属账号或访问范围',
 status VARCHAR(24) NOT NULL COMMENT '资源状态：疑似不存在、受限、长期不可用或已恢复',
 failure_count INT NOT NULL DEFAULT 0 COMMENT '连续有效失败检查次数',
 missing_count INT NOT NULL DEFAULT 0 COMMENT '连续有效确认资源不存在的次数',
 first_failed_at DATETIME NOT NULL COMMENT '本轮失效记录首次失败时间',
 last_failed_at DATETIME NOT NULL COMMENT '最近一次失败时间',
 last_checked_at DATETIME NOT NULL COMMENT '最近一次实际检查时间',
 last_counted_at DATETIME COMMENT '最近一次计入间隔失败检查的时间',
 last_seen_at DATETIME COMMENT '最近一次成功观察资源的时间',
 next_check_at DATETIME COMMENT '允许下次复查的时间',
 last_queued_at DATETIME COMMENT '最近一次复查任务重新入队时间',
 last_error_type VARCHAR(64) COMMENT '最近一次安全异常类别',
 title VARCHAR(255) COMMENT '失效资源最后已知标题',
 author_id VARCHAR(32) COMMENT '失效资源最后已知作者Pixiv ID，未知时为空',
 source_ids JSON COMMENT '与失效观察相关的同步订阅ID列表JSON，用于复查分发',
 series_refs JSON COMMENT '最后已知合集关系JSON，保留远端业务ID',
 archived BOOLEAN NOT NULL DEFAULT FALSE COMMENT '该资源是否曾有本地归档记录',
 PRIMARY KEY(resource_type,resource_id,scope),
 KEY idx_resource_due(scope,status,next_check_at),
 KEY idx_resource_last_failed(last_failed_at),
 KEY idx_resource_author(author_id),
 CONSTRAINT fk_resource_author FOREIGN KEY(author_id) REFERENCES authors(id) ON DELETE RESTRICT
) ENGINE=InnoDB COMMENT='按远端资源及账号范围持久化失效观察、失败计数和复查状态';
-- Marker inserted LAST: partial initialization cannot pass startup version check.
INSERT INTO schema_version(id,version) VALUES(1,10);
