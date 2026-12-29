-- MANUAL ONLY: pixiv_archive (MySQL 8.0+).
-- 仅用于新库初始化；运行时程序不会自动执行 DDL。
-- 已有数据库请按 sql/upgrades/ 中的手工升级脚本逐版本升级。
-- 本文件不包含 DROP TABLE，适用于全新的空数据库。
CREATE DATABASE IF NOT EXISTS pixiv_archive CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE pixiv_archive;

CREATE TABLE schema_version (
  id TINYINT UNSIGNED NOT NULL COMMENT '固定主键，仅允许为 1',
  version INT UNSIGNED NOT NULL COMMENT '当前数据库结构版本号',
  applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '结构版本最后确认或更新时间',
  PRIMARY KEY (id),
  CONSTRAINT chk_schema_version_singleton CHECK (id = 1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='数据库结构版本元数据';

INSERT INTO schema_version (id, version) VALUES (1, 9);

CREATE TABLE series (
  id VARCHAR(32) NOT NULL COMMENT 'Pixiv 系列 ID',
  type ENUM('novel','manga') NOT NULL COMMENT '系列类型：小说或漫画',
  title VARCHAR(255) NOT NULL COMMENT '系列标题',
  caption TEXT COMMENT '系列简介',
  author_id VARCHAR(32) NOT NULL COMMENT 'Pixiv 作者 ID',
  author_name VARCHAR(128) NOT NULL COMMENT '作者名称快照',
  published_total INT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'Pixiv 已发布作品总数',
  is_completed TINYINT(1) NOT NULL DEFAULT 0 COMMENT '系列是否已完结：0 否，1 是',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '本地首次创建时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '本地最后更新时间',
  PRIMARY KEY (type, id),
  KEY idx_series_author (author_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Pixiv 小说或漫画系列信息';

CREATE TABLE tags (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '标签本地主键',
  name VARCHAR(128) NOT NULL COMMENT 'Pixiv 原始标签名称',
  translated_name VARCHAR(128) COMMENT 'Pixiv 提供的标签翻译名称',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '标签首次入库时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_tag_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作品标签字典';

CREATE TABLE works (
  work_kind ENUM('illust','novel') NOT NULL COMMENT '作品身份命名空间，漫画和动图属于插画',
  id VARCHAR(32) NOT NULL COMMENT 'Pixiv 作品 ID',
  type ENUM('illust','manga','ugoira','novel') NOT NULL COMMENT '作品类型：插画、漫画、动图或小说',
  status ENUM('active','deleted','private','unavailable','auth_required','error') NOT NULL DEFAULT 'active' COMMENT '当前远端可访问状态',
  status_reason VARCHAR(1000) COMMENT '状态异常或不可访问原因',
  x_restrict TINYINT UNSIGNED NOT NULL DEFAULT 0 COMMENT 'Pixiv 内容限制等级',
  is_ai TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否标记为 AI 生成作品：0 否，1 是',
  series_type ENUM('novel','manga') COMMENT '所属合集类型，与系列 ID 共同构成外键',
  series_id VARCHAR(32) COMMENT '所属 Pixiv 系列 ID',
  series_order INT UNSIGNED COMMENT '作品在系列中的顺序',
  title VARCHAR(255) NOT NULL COMMENT '当前作品标题',
  caption TEXT COMMENT '当前作品简介或说明',
  author_id VARCHAR(32) NOT NULL COMMENT 'Pixiv 作者 ID',
  author_name VARCHAR(128) NOT NULL COMMENT '当前作者名称快照',
  page_count INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '作品页数或素材页数',
  remote_create_at DATETIME COMMENT 'Pixiv 作品创建时间（UTC 约定）',
  remote_update_at DATETIME NULL COMMENT 'Pixiv 作品最后更新时间（UTC 约定，可为空）',
  novel_content MEDIUMTEXT COMMENT '小说当前版本正文，仅小说使用',
  raw_meta JSON COMMENT 'Pixiv 当前原始元数据 JSON',
  version_token CHAR(64) NOT NULL COMMENT '当前版本内容指纹 SHA-256',
  current_version_no INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '当前生效的本地归档版本号',
  next_recheck_at DATETIME COMMENT '旧作品远端复查任务的下次允许投递时间',
  last_checked_at DATETIME COMMENT '最后一次成功检查 Pixiv 远端状态时间',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '作品首次归档时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '当前作品记录最后更新时间',
  PRIMARY KEY (work_kind,id),
  KEY idx_work_recheck (status,next_recheck_at,last_checked_at),
  CONSTRAINT chk_work_namespace CHECK ((work_kind='novel' AND type='novel') OR (work_kind='illust' AND type IN ('illust','manga','ugoira'))),
  KEY idx_type_status (type,status),
  KEY idx_author_id (author_id),
  KEY idx_remote_update_at (remote_update_at),
  KEY idx_series_lookup (series_type,series_id,series_order),
  KEY idx_library_browse (series_type,series_id,created_at),
  KEY idx_browse_standalone (series_id,work_kind,id,created_at),
  CONSTRAINT fk_works_series FOREIGN KEY (series_type,series_id) REFERENCES series(type,id) ON DELETE RESTRICT,
  CONSTRAINT chk_work_series_pair CHECK ((series_id IS NULL AND series_type IS NULL) OR (series_id IS NOT NULL AND series_type IS NOT NULL)),
  CONSTRAINT chk_work_series_kind CHECK (series_type IS NULL OR (series_type='novel' AND type='novel') OR (series_type='manga' AND type='manga'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作品当前状态与当前版本元数据';

CREATE TABLE work_history (
  work_kind ENUM('illust','novel') NOT NULL COMMENT '作品身份命名空间，漫画和动图属于插画',
  history_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '历史版本本地主键',
  work_id VARCHAR(32) NOT NULL COMMENT '关联的 Pixiv 作品 ID',
  version_num INT UNSIGNED NOT NULL COMMENT '作品本地不可变版本号',
  version_token CHAR(64) NOT NULL COMMENT '该历史版本内容指纹 SHA-256',
  title VARCHAR(255) NOT NULL COMMENT '该版本作品标题快照',
  caption TEXT COMMENT '该版本作品简介快照',
  tags_snapshot JSON COMMENT '该版本标签快照 JSON',
  remote_update_at DATETIME NULL COMMENT '该版本对应的 Pixiv 更新时间',
  novel_content MEDIUMTEXT COMMENT '该版本小说正文快照，仅小说使用',
  raw_meta JSON NOT NULL COMMENT '该版本 Pixiv 原始元数据 JSON',
  storage_path VARCHAR(1000) NOT NULL COMMENT '该版本归档目录路径',
  archived_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '该版本完成归档时间',
  PRIMARY KEY (history_id),
  UNIQUE KEY uk_work_version (work_kind,work_id, version_num),
  CONSTRAINT fk_wh_work_id FOREIGN KEY (work_kind,work_id) REFERENCES works(work_kind,id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作品不可变历史版本';

CREATE TABLE work_files (
  work_kind ENUM('illust','novel') NOT NULL COMMENT '作品身份命名空间，漫画和动图属于插画',
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '当前文件记录本地主键',
  work_id VARCHAR(32) NOT NULL COMMENT '关联的 Pixiv 作品 ID',
  page_index INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '作品页序号或文件逻辑序号',
  file_type ENUM('image','video','ugoira_zip','ugoira_meta','ugoira_mp4','novel_txt','cover') NOT NULL COMMENT '归档文件类型',
  file_path VARCHAR(1000) NOT NULL COMMENT '当前版本文件本地路径',
  file_size BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '文件大小，单位字节',
  file_hash CHAR(64) COMMENT '文件内容 SHA-256',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '当前文件记录创建时间',
  PRIMARY KEY (id),
  KEY idx_work_id (work_id),
  UNIQUE KEY uk_work_file_identity (work_kind,work_id, page_index, file_type),
  CONSTRAINT fk_wf_work_id FOREIGN KEY (work_kind,work_id) REFERENCES works(work_kind,id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作品当前版本文件索引';

CREATE TABLE work_history_files (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '历史文件记录本地主键',
  history_id BIGINT UNSIGNED NOT NULL COMMENT '关联的历史版本主键',
  page_index INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '作品页序号或文件逻辑序号',
  file_type ENUM('image','video','ugoira_zip','ugoira_meta','ugoira_mp4','novel_txt','cover') NOT NULL COMMENT '归档文件类型',
  backup_path VARCHAR(1000) NOT NULL COMMENT '历史版本文件本地路径',
  file_size BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '文件大小，单位字节',
  file_hash CHAR(64) COMMENT '文件内容 SHA-256',
  remote_url TEXT COMMENT '归档时对应的 Pixiv 远端素材 URL',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '历史文件记录创建时间',
  PRIMARY KEY (id),
  KEY idx_history_id (history_id),
  UNIQUE KEY uk_history_file_identity (history_id, page_index, file_type),
  CONSTRAINT fk_whf_history_id FOREIGN KEY (history_id) REFERENCES work_history(history_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作品历史版本文件索引';

CREATE TABLE work_tag_relation (
  work_kind ENUM('illust','novel') NOT NULL COMMENT '作品身份命名空间，漫画和动图属于插画',
  work_id VARCHAR(32) NOT NULL COMMENT 'Pixiv 作品 ID',
  tag_id INT UNSIGNED NOT NULL COMMENT '标签本地主键',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '作品与标签关系创建时间',
  PRIMARY KEY (work_kind,work_id,tag_id),
  KEY idx_tag_id (tag_id),
  CONSTRAINT fk_wtr_tag_id FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE,
  CONSTRAINT fk_wtr_work_id FOREIGN KEY (work_kind,work_id) REFERENCES works(work_kind,id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作品与标签多对多关系';

CREATE TABLE sync_sources (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '同步源本地主键',
  type ENUM('author','bookmarks','novel_series','manga_series','followed_series','watchlist','followed_authors') NOT NULL COMMENT '同步源类型：作者、收藏、小说合集、漫画合集、追更清单或兼容旧小说追更',
  remote_user_id VARCHAR(32) NOT NULL COMMENT '远端用户或合集 ID；self 表示相应凭据的当前账号',
  restrict_mode ENUM('public','private') NOT NULL DEFAULT 'public' COMMENT '收藏可见范围：公开或私密',
  include_illust TINYINT(1) NOT NULL DEFAULT 1 COMMENT '是否同步插画/漫画/Ugoira',
  include_novel TINYINT(1) NOT NULL DEFAULT 1 COMMENT '是否同步小说',
  expand_series TINYINT(1) NOT NULL DEFAULT 0 COMMENT '收藏扫描是否展开并持续订阅所属合集，默认关闭',
  author_graph_depth INT NULL COMMENT '作者发现最短深度，NULL 表示非关系图管理',
  enabled TINYINT(1) NOT NULL DEFAULT 1 COMMENT '同步源是否启用',
  interval_seconds INT UNSIGNED NOT NULL DEFAULT 21600 COMMENT '自动同步周期，单位秒',
  frontier_json JSON COMMENT '上次成功同步保存的增量边界 JSON',
  account_id VARCHAR(32) COMMENT 'self 来源分页进度所属的已验证账号 ID',
  scan_state_json JSON COMMENT '未完成扫描的分页游标、候选边界和全量模式；完成后清空',
  next_run_at DATETIME COMMENT '下一次计划执行时间',
  last_run_at DATETIME COMMENT '最近一次开始执行时间',
  last_success_at DATETIME COMMENT '最近一次成功执行时间',
  last_error VARCHAR(1000) COMMENT '最近一次同步错误摘要',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '同步源创建时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '同步源最后更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_sync_source_identity (type, remote_user_id, restrict_mode),
  KEY idx_sync_due (enabled, next_run_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='作者、收藏、合集及兼容旧小说追更的持久化自动同步配置';

CREATE TABLE author_relations (
  source_author_id VARCHAR(32) NOT NULL COMMENT '来源作者 ID',
  target_author_id VARCHAR(32) NOT NULL COMMENT '目标作者 ID',
  relation VARCHAR(16) NOT NULL COMMENT '发现关系类型',
  last_seen_at DATETIME NOT NULL COMMENT '最近发现时间',
  PRIMARY KEY (source_author_id, target_author_id, relation)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='作者之间的发现关系';

CREATE TABLE work_sources (
  work_kind ENUM('illust','novel') NOT NULL COMMENT '作品身份命名空间，漫画和动图属于插画',
  work_id VARCHAR(32) NOT NULL COMMENT 'Pixiv 作品 ID',
  source_id BIGINT UNSIGNED NOT NULL COMMENT '发现该作品的同步源 ID',
  first_seen_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '该同步源首次发现作品时间',
  last_seen_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '该同步源最近一次发现作品时间',
  PRIMARY KEY (work_kind,work_id, source_id),
  KEY idx_work_sources_source (source_id, last_seen_at),
  CONSTRAINT fk_ws_work_id FOREIGN KEY (work_kind,work_id) REFERENCES works(work_kind,id) ON DELETE CASCADE,
  CONSTRAINT fk_ws_source_id FOREIGN KEY (source_id) REFERENCES sync_sources(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='归档作品与同步来源的多对多追踪关系';

-- 按系列跟踪所有已发现的作品，包括尚未成功归档的成员。
CREATE TABLE series_members (
  series_type ENUM('novel','manga') NOT NULL COMMENT '合集类型，与系列 ID 共同组成成员身份',
  series_id VARCHAR(32) NOT NULL COMMENT '系列 ID，关联 series(type,id)',
  work_id VARCHAR(32) NOT NULL COMMENT '系列作品 Pixiv ID，可先于归档作品记录存在',
  series_order INT UNSIGNED COMMENT '系列作品序号',
  status ENUM('discovered','queued','archived','failed') NOT NULL DEFAULT 'discovered' COMMENT '发现、排队、归档成功或最终失败',
  last_error VARCHAR(1000) COMMENT '最后一次终态错误的安全摘要',
  discovered_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '首次发现时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '成员状态最后更新时间',
  PRIMARY KEY (series_type,series_id,work_id),
  KEY idx_series_members_status (series_type,series_id,status),
  KEY idx_series_members_work (work_id),
  CONSTRAINT fk_series_member_parent FOREIGN KEY (series_type,series_id) REFERENCES series(type,id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='系列作品发现、排队和归档进度';

CREATE TABLE account_migration_state (
  id INT NOT NULL COMMENT '固定主键，应用使用 1',
  active_user_id VARCHAR(32) NOT NULL COMMENT '当前允许执行迁移的 Pixiv 账号 ID',
  activated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '最近一次账号激活时间',
  PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='跨进程账号迁移协调状态';

CREATE TABLE account_migration_runs (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '收藏迁移任务本地主键',
  target_user_id VARCHAR(32) NOT NULL COMMENT '目标 Pixiv 账号 ID',
  automatic_key VARCHAR(32) COMMENT '自动任务按账号去重，手动任务为空',
  status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT '任务状态：等待、执行、暂停或完成',
  scan_phase VARCHAR(16) NOT NULL DEFAULT 'works' COMMENT '本地清单扫描阶段：作品、合集、订阅或完成',
  scan_cursor JSON COMMENT '本地清单分页扫描位置',
  last_error VARCHAR(1000) COMMENT '最近一次安全错误摘要',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '任务创建时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '任务最后更新时间',
  finished_at DATETIME COMMENT '任务结束时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_account_migration_automatic (automatic_key),
  KEY idx_account_migration_runs_target (target_user_id,status,id),
  CONSTRAINT chk_account_run_status CHECK (status IN ('pending','running','paused','completed')),
  CONSTRAINT chk_account_run_phase CHECK (scan_phase IN ('works','series','sources','done'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='按账号持久化的作品收藏与合集追更迁移任务';

CREATE TABLE account_migration_items (
  run_id BIGINT UNSIGNED NOT NULL COMMENT '所属迁移任务 ID',
  kind VARCHAR(16) NOT NULL COMMENT '迁移对象类型：插画、小说、漫画合集或小说合集',
  target_id VARCHAR(32) NOT NULL COMMENT 'Pixiv 作品或合集 ID',
  status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT '项目状态：等待、执行、成功、失败或跳过',
  attempts INT NOT NULL DEFAULT 0 COMMENT '远端操作已尝试次数',
  next_attempt_at DATETIME COMMENT '允许下次重试的时间',
  last_error_type VARCHAR(64) COMMENT '最近一次错误类型',
  last_error VARCHAR(1000) COMMENT '最近一次安全错误摘要',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '项目首次发现时间',
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '项目最后更新时间',
  finished_at DATETIME COMMENT '项目结束时间',
  PRIMARY KEY (run_id,kind,target_id),
  KEY idx_account_migration_items_due (run_id,status,next_attempt_at),
  CONSTRAINT fk_account_migration_item_run FOREIGN KEY (run_id) REFERENCES account_migration_runs(id) ON DELETE CASCADE,
  CONSTRAINT chk_account_item_kind CHECK (kind IN ('illust','novel','series_manga','series_novel')),
  CONSTRAINT chk_account_item_status CHECK (status IN ('pending','running','succeeded','failed','skipped'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='迁移项目的重试、幂等与失败记录';


CREATE TABLE pixiv_resource_status (
  resource_type VARCHAR(20) NOT NULL COMMENT '资源类型：作者、小说、插画或合集',
  resource_id VARCHAR(32) NOT NULL COMMENT '远端资源 ID',
  scope VARCHAR(64) NOT NULL COMMENT '观察所属的账号执行范围',
  status VARCHAR(24) NOT NULL COMMENT '疑似不存在、受限、长期不可用或恢复',
  failure_count INT NOT NULL DEFAULT 0 COMMENT '连续有效失败检查次数',
  missing_count INT NOT NULL DEFAULT 0 COMMENT '连续间隔检查仍不存在次数',
  first_failed_at DATETIME NOT NULL COMMENT '首次观察失败时间',
  last_failed_at DATETIME NOT NULL COMMENT '最近失败时间',
  last_checked_at DATETIME NOT NULL COMMENT '最近实际检查时间',
  last_counted_at DATETIME NULL COMMENT '最近一次计入间隔检查的时间',
  last_seen_at DATETIME NULL COMMENT '最近成功观察时间',
  next_check_at DATETIME NULL COMMENT '允许下次检查时间',
  last_queued_at DATETIME NULL COMMENT '最近自动复查投递时间',
  last_error_type VARCHAR(64) NULL COMMENT '安全异常类别',
  title VARCHAR(255) NULL COMMENT '最后已知标题',
  author_id VARCHAR(32) NULL COMMENT '最后已知作者 ID',
  author_name VARCHAR(128) NULL COMMENT '最后已知作者名称',
  source_ids JSON NULL COMMENT '观察到的同步来源 ID 清单',
  series_refs JSON NULL COMMENT '最后已知的合集关系',
  archived BOOLEAN NOT NULL DEFAULT FALSE COMMENT '是否已保存过本地资源',
  PRIMARY KEY (resource_type, resource_id, scope),
  KEY idx_resource_due (scope,status,next_check_at),
  KEY idx_resource_last_failed (last_failed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='远端资源失效和恢复的持久化观察记录';
