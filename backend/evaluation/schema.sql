CREATE TABLE IF NOT EXISTS datasets (
    domain TEXT, set_id TEXT, version TEXT, manifest TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (domain, set_id, version)
);
CREATE TABLE IF NOT EXISTS mandatory (domain TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS plans (
    evaluation_id TEXT PRIMARY KEY, plan TEXT NOT NULL, invalid INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS results (
    evaluation_id TEXT, domain TEXT, set_id TEXT, version TEXT, metric TEXT,
    payload TEXT NOT NULL, conflict INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (evaluation_id, domain, set_id, version, metric)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY, created TEXT NOT NULL, actor TEXT NOT NULL,
    evaluation_id TEXT, kind TEXT NOT NULL, details TEXT NOT NULL
);
