CREATE TABLE IF NOT EXISTS preview_tasks (
	id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
	owner_id BIGINT UNSIGNED,
	text TEXT NOT NULL,
	voice VARCHAR(120) NOT NULL,
	rate DOUBLE NOT NULL,
	pitch DOUBLE NOT NULL,
	state ENUM('pending','running','ready','failed') NOT NULL,
	attempt INTEGER UNSIGNED NOT NULL DEFAULT 0,
	claim_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin,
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
