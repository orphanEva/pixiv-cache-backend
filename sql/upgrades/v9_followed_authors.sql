-- Existing schema v9 only. Back up and stop all API/worker processes first.
-- Appends one enum value; does not modify existing source identities or work data.
-- Repeatable on v9. Stop on errors; MySQL DDL commits implicitly.
DELIMITER $$
CREATE PROCEDURE pixiv_add_followed_authors()
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_version WHERE id=1 AND version=9) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='followed_authors patch requires schema_version 9';
  END IF;
  IF EXISTS (SELECT 1 FROM sync_sources WHERE CAST(type AS CHAR) NOT IN
    ('author','bookmarks','novel_series','manga_series','followed_series','watchlist','followed_authors')) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='Unknown sync source type; review before changing enum';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM information_schema.COLUMNS
      WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='sync_sources'
        AND COLUMN_NAME='type' AND COLUMN_TYPE=
        'enum(''author'',''bookmarks'',''novel_series'',''manga_series'',''followed_series'',''watchlist'',''followed_authors'')') THEN
    ALTER TABLE sync_sources MODIFY COLUMN type
      ENUM('author','bookmarks','novel_series','manga_series','followed_series','watchlist','followed_authors')
      NOT NULL COMMENT '同步源类型：作者、收藏、合集、追更、关注作者';
  END IF;
END$$
DELIMITER ;
CALL pixiv_add_followed_authors();
DROP PROCEDURE pixiv_add_followed_authors;
SHOW COLUMNS FROM sync_sources WHERE Field='type';
