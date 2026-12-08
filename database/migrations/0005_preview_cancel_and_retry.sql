-- Append the cancellation state without reordering the existing enum values.
SET @preview_sql = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'preview_tasks' AND COLUMN_NAME = 'state'
          AND COLUMN_TYPE = 'enum(''pending'',''running'',''ready'',''failed'')'
    ),
    'ALTER TABLE preview_tasks MODIFY COLUMN state ENUM(''pending'',''running'',''ready'',''failed'',''cancelled'') NOT NULL',
    'SELECT 1'
);
PREPARE preview_change FROM @preview_sql;
EXECUTE preview_change;
DEALLOCATE PREPARE preview_change;

SET @preview_sql = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'preview_tasks' AND COLUMN_NAME = 'retry_id'
    ),
    'SELECT 1',
    'ALTER TABLE preview_tasks ADD COLUMN retry_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin'
);
PREPARE preview_change FROM @preview_sql;
EXECUTE preview_change;
DEALLOCATE PREPARE preview_change;

INSERT INTO schema_migrations (version) VALUES (5) ON DUPLICATE KEY UPDATE version = version;
