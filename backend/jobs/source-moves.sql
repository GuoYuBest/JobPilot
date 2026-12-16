CREATE TABLE source_moves (
    move_id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES sources(source_id),
    from_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    to_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    recorded_at TEXT NOT NULL,
    CHECK (from_job_id <> to_job_id)
);
CREATE INDEX moves_source ON source_moves(source_id);
PRAGMA user_version = 2;
