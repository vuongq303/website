-- MySQL 8.0.16+ bootstrap. Change both database references for a custom name.
CREATE DATABASE IF NOT EXISTS `ai_video_translator` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
USE `ai_video_translator`;

CREATE TABLE IF NOT EXISTS schema_migrations (
	version INTEGER UNSIGNED NOT NULL,
	applied_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (version)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS users (
	id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
	email VARCHAR(254) COLLATE utf8mb4_bin NOT NULL,
	password_hash VARCHAR(255) NOT NULL,
	`role` ENUM('admin','user') NOT NULL,
	quota_bytes BIGINT NOT NULL,
	created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
	CHECK (quota_bytes > 0),
	UNIQUE (email)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sessions (
	token_hash BINARY(32) NOT NULL,
	user_id BIGINT UNSIGNED NOT NULL,
	expires_at DATETIME(6) NOT NULL,
	PRIMARY KEY (token_hash),
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
	INDEX sessions_expiry (expires_at)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS jobs (
	id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	owner_id BIGINT UNSIGNED NOT NULL,
	name TEXT NOT NULL,
	source_name VARCHAR(255) NOT NULL,
	state VARCHAR(24) NOT NULL,
	stage VARCHAR(32) NOT NULL DEFAULT '',
	progress DOUBLE NOT NULL DEFAULT 0,
	processed_seconds DOUBLE NOT NULL DEFAULT 0,
	message TEXT NOT NULL,
	error TEXT,
	options JSON NOT NULL DEFAULT (JSON_OBJECT()),
	metadata JSON NOT NULL DEFAULT (JSON_OBJECT()),
	result JSON NOT NULL DEFAULT (JSON_OBJECT()),
	created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	queued_at DATETIME(6),
	started_at DATETIME(6),
	elapsed_seconds DOUBLE NOT NULL DEFAULT 0,
	stage_started_at DATETIME(6),
	control ENUM('pause','cancel'),
	PRIMARY KEY (id),
	CHECK (progress BETWEEN 0 AND 100),
	CHECK (processed_seconds >= 0),
	FOREIGN KEY(owner_id) REFERENCES users (id),
	INDEX jobs_owner (owner_id, created_at DESC, id),
	INDEX jobs_queue (state, queued_at, id)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS uploads (
	id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	owner_id BIGINT UNSIGNED NOT NULL,
	source_name TEXT NOT NULL,
	size BIGINT NOT NULL,
	`offset` BIGINT NOT NULL DEFAULT 0,
	state ENUM('receiving','finalized','cancelled','expired') NOT NULL,
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
	created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
	CHECK (size > 0),
	CHECK (`offset` BETWEEN 0 AND size),
	FOREIGN KEY(owner_id) REFERENCES users (id),
	UNIQUE (job_id),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE SET NULL,
	INDEX uploads_expiry (state, updated_at),
	INDEX uploads_owner (owner_id, state)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS logs (
	seq BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	time DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	message TEXT NOT NULL,
	PRIMARY KEY (seq),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE,
	INDEX logs_job (job_id, seq)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS job_stages (
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	generation VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	stage VARCHAR(32) NOT NULL,
	stage_index INTEGER UNSIGNED NOT NULL,
	state ENUM('pending','running','completed','paused','cancelled','failed') NOT NULL,
	active_slot TINYINT GENERATED ALWAYS AS (CASE WHEN state IN ('pending', 'running') THEN 1 END) STORED,
	attempt INTEGER UNSIGNED NOT NULL DEFAULT 0,
	claim_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
	lease_until DATETIME(6),
	dispatch_after DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	result JSON NOT NULL DEFAULT (JSON_OBJECT()),
	message TEXT NOT NULL DEFAULT (''),
	error TEXT,
	created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	started_at DATETIME(6),
	finished_at DATETIME(6),
	PRIMARY KEY (job_id, generation, stage_index),
	UNIQUE (job_id, generation, stage),
	UNIQUE (job_id, active_slot),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE,
	INDEX job_stages_dispatch (state, dispatch_after),
	INDEX job_stages_lease (state, lease_until)
) ENGINE=InnoDB CHARSET=utf8mb4;

INSERT INTO schema_migrations (version) VALUES (1) ON DUPLICATE KEY UPDATE version = version;

CREATE TABLE IF NOT EXISTS preview_tasks (
	id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	owner_id BIGINT UNSIGNED,
	text TEXT NOT NULL,
	voice VARCHAR(120) NOT NULL,
	rate DOUBLE NOT NULL,
	pitch DOUBLE NOT NULL,
	state ENUM('pending','running','ready','failed','cancelled') NOT NULL,
	attempt INTEGER UNSIGNED NOT NULL DEFAULT 0,
	claim_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
	retry_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
	lease_until DATETIME(6),
	available_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	error TEXT,
	created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
	CHECK (rate BETWEEN 0.5 AND 2),
	CHECK (pitch BETWEEN -12 AND 12),
	FOREIGN KEY(owner_id) REFERENCES users (id) ON DELETE CASCADE,
	INDEX preview_tasks_lease (state, lease_until),
	INDEX preview_tasks_owner (owner_id, id),
	INDEX preview_tasks_queue (state, available_at, id)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS worker_heartbeats (
	id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	hostname VARCHAR(255) NOT NULL,
	pid INTEGER UNSIGNED NOT NULL,
	state VARCHAR(24) NOT NULL,
	active_job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
	stage VARCHAR(32),
	resources JSON NOT NULL DEFAULT (JSON_OBJECT()),
	started_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	last_seen DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (id),
	FOREIGN KEY(active_job_id) REFERENCES jobs (id) ON DELETE SET NULL,
	INDEX worker_heartbeats_seen (last_seen)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS job_timelines (
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	language VARCHAR(16),
	duration DOUBLE,
	payload JSON NOT NULL DEFAULT (JSON_OBJECT()),
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (job_id),
	CHECK (duration >= 0),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS job_speakers (
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	speaker_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
	name VARCHAR(255),
	voice VARCHAR(120),
	payload JSON NOT NULL DEFAULT (JSON_OBJECT()),
	PRIMARY KEY (job_id, speaker_id),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS job_segments (
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	segment_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
	position INTEGER UNSIGNED NOT NULL,
	start_seconds DOUBLE NOT NULL,
	end_seconds DOUBLE NOT NULL,
	speaker_id VARCHAR(128) COLLATE utf8mb4_bin,
	source_text LONGTEXT NOT NULL,
	translation LONGTEXT NOT NULL,
	payload JSON NOT NULL DEFAULT (JSON_OBJECT()),
	PRIMARY KEY (job_id, segment_id),
	CHECK (start_seconds >= 0 AND end_seconds >= start_seconds),
	UNIQUE (job_id, position),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE,
	INDEX job_segments_speaker (job_id, speaker_id)
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS job_files (
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	kind VARCHAR(80) COLLATE utf8mb4_bin NOT NULL,
	storage ENUM('originals','work','output') NOT NULL,
	filename VARCHAR(255) COLLATE utf8mb4_bin NOT NULL,
	size_bytes BIGINT UNSIGNED NOT NULL,
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (job_id, kind, storage, filename),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE
) ENGINE=InnoDB CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS job_subtitles (
	job_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	format ENUM('srt','vtt','ass') NOT NULL,
	filename VARCHAR(255) COLLATE utf8mb4_bin NOT NULL,
	size_bytes BIGINT UNSIGNED NOT NULL,
	updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
	PRIMARY KEY (job_id, format),
	FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE
) ENGINE=InnoDB CHARSET=utf8mb4;

UPDATE job_stages SET dispatch_after = CURRENT_TIMESTAMP(6)
WHERE state = 'pending' AND NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 2);
INSERT INTO schema_migrations (version) VALUES (2) ON DUPLICATE KEY UPDATE version = version;

INSERT INTO job_files (job_id, kind, storage, filename, size_bytes, updated_at)
SELECT j.id, 'source', 'originals', j.source_name, u.size, u.updated_at
FROM jobs j JOIN uploads u ON u.job_id = j.id AND u.state = 'finalized'
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 3)
  AND NOT EXISTS (
    SELECT 1 FROM job_files f
    WHERE f.job_id = j.id AND f.kind = 'source' AND f.storage = 'originals' AND f.filename = j.source_name
  );

INSERT INTO schema_migrations (version) VALUES (3) ON DUPLICATE KEY UPDATE version = version;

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
