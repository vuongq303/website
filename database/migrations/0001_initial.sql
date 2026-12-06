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
