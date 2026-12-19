-- Optional manual performance patch for schema v9 (MySQL 8).
-- Back up first; apply with API/workers stopped and adequate free disk.
-- Safe to repeat, including when the identical index was tested INVISIBLE.
-- The application never executes DDL; schema_version remains 9.
DELIMITER $$
CREATE PROCEDURE pixiv_add_library_browse_index()
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_version WHERE id=1 AND version=9) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='library browse index requires schema_version 9';
  END IF;

  IF NOT EXISTS (SELECT 1 FROM information_schema.STATISTICS
      WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
        AND INDEX_NAME='idx_library_browse') THEN
    ALTER TABLE works ADD INDEX idx_library_browse (series_type,series_id,created_at),
      ALGORITHM=INPLACE, LOCK=NONE;
  ELSE
    IF (SELECT COUNT(*) FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
          AND INDEX_NAME='idx_library_browse') <> 3
      OR (SELECT COUNT(*) FROM information_schema.STATISTICS
          WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
            AND INDEX_NAME='idx_library_browse' AND NON_UNIQUE=1 AND SUB_PART IS NULL
            AND ((SEQ_IN_INDEX=1 AND COLUMN_NAME='series_type')
              OR (SEQ_IN_INDEX=2 AND COLUMN_NAME='series_id')
              OR (SEQ_IN_INDEX=3 AND COLUMN_NAME='created_at'))) <> 3 THEN
      SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='existing idx_library_browse has unexpected definition';
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='works'
          AND INDEX_NAME='idx_library_browse' AND IS_VISIBLE='NO') THEN
      ALTER TABLE works ALTER INDEX idx_library_browse VISIBLE;
    END IF;
  END IF;
END$$
DELIMITER ;
CALL pixiv_add_library_browse_index();
DROP PROCEDURE pixiv_add_library_browse_index;
SHOW INDEX FROM works WHERE Key_name='idx_library_browse';
