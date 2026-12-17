-- 普通讨论可能没有 tasks 快照。请求只能归属一个可信会话。
CREATE TABLE IF NOT EXISTS context_requests (
    request_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    UNIQUE (session_id, request_id)
) STRICT;

CREATE TABLE IF NOT EXISTS context_messages (
    sequence INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    UNIQUE (session_id, message_id),
    FOREIGN KEY (session_id, request_id) REFERENCES context_requests(session_id, request_id)
) STRICT;
CREATE INDEX IF NOT EXISTS context_history ON context_messages(session_id, sequence);

CREATE TABLE IF NOT EXISTS context_summaries (
    session_id TEXT NOT NULL,
    summary_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    content TEXT NOT NULL,
    model TEXT NOT NULL,
    tokens_before INTEGER NOT NULL CHECK (tokens_before > 0),
    tokens_after INTEGER NOT NULL CHECK (tokens_after > 0),
    parent_summary_id TEXT CHECK (parent_summary_id <> summary_id),
    UNIQUE (session_id, summary_id),
    UNIQUE (session_id, version),
    FOREIGN KEY (session_id, request_id) REFERENCES context_requests(session_id, request_id),
    FOREIGN KEY (session_id, parent_summary_id) REFERENCES context_summaries(session_id, summary_id)
) STRICT;
CREATE INDEX IF NOT EXISTS context_children ON context_summaries(session_id, parent_summary_id);

CREATE TABLE IF NOT EXISTS context_sources (
    session_id TEXT NOT NULL,
    summary_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (session_id, summary_id, message_id),
    FOREIGN KEY (session_id, summary_id) REFERENCES context_summaries(session_id, summary_id),
    FOREIGN KEY (session_id, message_id) REFERENCES context_messages(session_id, message_id)
) STRICT;
CREATE INDEX IF NOT EXISTS context_by_message ON context_sources(session_id, message_id);

CREATE TABLE IF NOT EXISTS context_calls (
    sequence INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    call_id TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL,
    role TEXT NOT NULL,
    phase TEXT NOT NULL,
    UNIQUE (session_id, call_id),
    FOREIGN KEY (session_id, request_id) REFERENCES context_requests(session_id, request_id)
) STRICT;
CREATE INDEX IF NOT EXISTS context_by_request ON context_calls(session_id, request_id);

CREATE TABLE IF NOT EXISTS context_usages (
    session_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    summary_id TEXT NOT NULL,
    PRIMARY KEY (session_id, call_id, summary_id),
    FOREIGN KEY (session_id, call_id) REFERENCES context_calls(session_id, call_id),
    FOREIGN KEY (session_id, summary_id) REFERENCES context_summaries(session_id, summary_id)
) STRICT;
CREATE INDEX IF NOT EXISTS context_by_summary ON context_usages(session_id, summary_id);

PRAGMA user_version = 1;
