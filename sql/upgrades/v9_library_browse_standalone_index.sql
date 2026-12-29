-- Optional manual performance patch for schema v9 (MySQL 8).
-- Back up first; apply with API/workers stopped and adequate free disk.
-- Safe to repeat, including when the identical index was tested INVISIBLE.
-- The application never executes DDL; schema_version remains 9.
-- Covers the standalone-works branch of /api/library/browse:
-- WHERE series_id IS NULL GROUP BY work_kind, id with MAX(created_at)
-- becomes a covering index-only streaming aggregate (no temp table).
DELIMITER $$
CREATE PROCEDURE pixiv_add_browse_standalone_index()
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_version WHERE id=1 AND version=9) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='browse standalone index requires schema_version 9';
  END IF;

  IF NOT EXISTS (SELECT 1 FROM information_schema.STATISTICS
      WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
        AND INDEX_NAME='idx_browse_standalone') THEN
    ALTER TABLE works ADD INDEX idx_browse_standalone (series_id,work_kind,id,created_at),
      ALGORITHM=INPLACE, LOCK=NONE;
  ELSE
    IF (SELECT COUNT(*) FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
          AND INDEX_NAME='idx_browse_standalone') <> 4
      OR (SELECT COUNT(*) FROM information_schema.STATISTICS
          WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
            AND INDEX_NAME='idx_browse_standalone' AND NON_UNIQUE=1 AND SUB_PART IS NULL
            AND ((SEQ_IN_INDEX=1 AND COLUMN_NAME='series_id')
              OR (SEQ_IN_INDEX=2 AND COLUMN_NAME='work_kind')
              OR (SEQ_IN_INDEX=3 AND COLUMN_NAME='id')
              OR (SEQ_IN_INDEX=4 AND COLUMN_NAME='created_at'))) <> 4 THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='existing idx_browse_standalone has unexpected definition';
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
          AND INDEX_NAME='idx_browse_standalone' AND IS_VISIBLE='NO') THEN
      ALTER TABLE works ALTER INDEX idx_browse_standalone VISIBLE;
    END IF;
  END IF;
END$$
DELIMITER ;
CALL pixiv_add_browse_standalone_index();
DROP PROCEDURE pixiv_add_browse_standalone_index;
SHOW INDEX FROM works WHERE Key_name='idx_browse_standalone';
