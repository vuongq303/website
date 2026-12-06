-- Run on the existing application database. Repairs compatible missing columns; preserves existing values.

SET @repair_sql = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'jobs' AND COLUMN_NAME = 'elapsed_seconds'
    ),
    'SELECT 1',
    'ALTER TABLE jobs ADD COLUMN elapsed_seconds DOUBLE NOT NULL DEFAULT 0'
);
PREPARE repair_column FROM @repair_sql;
EXECUTE repair_column;
DEALLOCATE PREPARE repair_column;

SET @repair_sql = IF(
    EXISTS (
        SELECT 1 FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'jobs' AND COLUMN_NAME = 'stage_started_at'
    ),
    'SELECT 1',
    'ALTER TABLE jobs ADD COLUMN stage_started_at DATETIME(6)'
);
PREPARE repair_column FROM @repair_sql;
EXECUTE repair_column;
DEALLOCATE PREPARE repair_column;

INSERT INTO schema_migrations (version) VALUES (4) ON DUPLICATE KEY UPDATE version = version;
