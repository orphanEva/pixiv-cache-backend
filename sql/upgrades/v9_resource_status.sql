-- MANUAL ONLY: select your existing v9 pixiv_archive database before executing.
-- Additive and idempotent. Does not change schema_version or existing tables.
CREATE TABLE IF NOT EXISTS pixiv_resource_status (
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
