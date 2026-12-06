-- Existing schema v9 only. First apply v9_followed_authors.sql.
-- Stop API and workers, back up the database and archive files.
-- Repeatable; does not delete data or change schema_version.
DELIMITER $$
CREATE PROCEDURE pixiv_add_author_graph()
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_version WHERE id=1 AND version=9) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='author graph patch requires schema_version 9';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.COLUMNS
      WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='sync_sources'
        AND COLUMN_NAME='type' AND LOCATE('followed_authors', COLUMN_TYPE)>0) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='apply v9_followed_authors.sql first';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.COLUMNS
      WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='sync_sources'
        AND COLUMN_NAME='author_graph_depth') THEN
    ALTER TABLE sync_sources ADD COLUMN author_graph_depth INT NULL
      COMMENT 'Minimum observed author discovery depth; NULL means not graph-managed';
  END IF;
  CREATE TABLE IF NOT EXISTS author_relations (
    source_author_id VARCHAR(32) NOT NULL,
    target_author_id VARCHAR(32) NOT NULL,
    relation VARCHAR(16) NOT NULL,
    last_seen_at DATETIME NOT NULL,
    PRIMARY KEY (source_author_id, target_author_id, relation)
  ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
END$$
DELIMITER ;
CALL pixiv_add_author_graph();
DROP PROCEDURE pixiv_add_author_graph;
SHOW COLUMNS FROM sync_sources WHERE Field='author_graph_depth';
SHOW CREATE TABLE author_relations;
