INSERT INTO job_files (job_id, kind, storage, filename, size_bytes, updated_at)
SELECT j.id, 'source', 'originals', j.source_name, u.size, u.updated_at
FROM jobs j JOIN uploads u ON u.job_id = j.id AND u.state = 'finalized'
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 3)
  AND NOT EXISTS (
    SELECT 1 FROM job_files f
    WHERE f.job_id = j.id AND f.kind = 'source' AND f.storage = 'originals' AND f.filename = j.source_name
  );

INSERT INTO schema_migrations (version) VALUES (3) ON DUPLICATE KEY UPDATE version = version;
