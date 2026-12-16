CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    title TEXT NOT NULL,
    company TEXT,
    team TEXT,
    city TEXT,
    employer_job_id TEXT,
    official_url TEXT
);

CREATE TABLE sources (
    source_id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    kind TEXT NOT NULL,
    platform TEXT NOT NULL,
    platform_job_id TEXT,
    source_url TEXT,
    UNIQUE (platform, platform_job_id)
);
CREATE INDEX sources_job ON sources(job_id);

CREATE TABLE snapshots (
    snapshot_id TEXT PRIMARY KEY NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources(source_id),
    source_url TEXT,
    employer_job_id TEXT,
    official_url TEXT,
    collected_at TEXT NOT NULL,
    published_at TEXT,
    updated_at TEXT,
    raw_text TEXT NOT NULL,
    parsed TEXT NOT NULL,
    UNIQUE (source_id, snapshot_id)
);
CREATE INDEX snapshots_source ON snapshots(source_id, collected_at);

CREATE TABLE verifications (
    verification_id TEXT PRIMARY KEY NOT NULL,
    source_id TEXT NOT NULL REFERENCES sources(source_id),
    snapshot_id TEXT,
    checked_at TEXT NOT NULL,
    status TEXT NOT NULL,
    evidence TEXT NOT NULL,
    FOREIGN KEY (source_id, snapshot_id) REFERENCES snapshots(source_id, snapshot_id)
);
CREATE INDEX verifications_source ON verifications(source_id, checked_at);

CREATE TABLE relations (
    job_id TEXT NOT NULL REFERENCES jobs(job_id),
    other_job_id TEXT NOT NULL REFERENCES jobs(job_id),
    status TEXT NOT NULL,
    evidence TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    CHECK (job_id <> other_job_id)
);
CREATE UNIQUE INDEX relation_pair_time ON relations(
    min(job_id, other_job_id), max(job_id, other_job_id), recorded_at
);
PRAGMA user_version = 1;
