-- 每轮只有一个持锁者。催办只写 events，读不到任务正文。
CREATE TABLE IF NOT EXISTS rounds (
    id TEXT PRIMARY KEY,
    owner INTEGER NOT NULL,
    started REAL NOT NULL,
    finished REAL,
    state TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    checkpoint TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    created REAL NOT NULL,
    done_by TEXT REFERENCES rounds(id),
    UNIQUE(kind, key)
);
CREATE INDEX IF NOT EXISTS todo ON events(id) WHERE done_by IS NULL;
-- 保留原事件键去重。只有同一次核销明确登记的纯研究续做可以让路。
CREATE TABLE IF NOT EXISTS research_continuations (
    event INTEGER PRIMARY KEY REFERENCES events(id),
    origin TEXT NOT NULL REFERENCES rounds(id)
);
CREATE TABLE IF NOT EXISTS review_inputs (
    sha TEXT PRIMARY KEY,
    inputs TEXT NOT NULL,
    revision INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    round_id TEXT NOT NULL REFERENCES rounds(id),
    event_id INTEGER NOT NULL REFERENCES events(id),
    PRIMARY KEY (round_id, event_id)
);
CREATE TABLE IF NOT EXISTS waits (
    topic TEXT PRIMARY KEY,
    deadline REAL NOT NULL,
    period REAL NOT NULL CHECK(period > 0),
    watch INTEGER NOT NULL,
    baseline TEXT NOT NULL,
    pending INTEGER REFERENCES events(id)
);
CREATE TABLE IF NOT EXISTS reviews (
    topic TEXT NOT NULL,
    deadline REAL NOT NULL,
    observed TEXT NOT NULL,
    outcome TEXT NOT NULL,
    PRIMARY KEY(topic, deadline)
);
-- 只读观测独立保存。中断未取得终态时只在原事件重放，不阻断其他工作。
CREATE TABLE IF NOT EXISTS runtime_observations (
    key TEXT PRIMARY KEY,
    origin TEXT NOT NULL REFERENCES rounds(id),
    event INTEGER NOT NULL REFERENCES events(id),
    state TEXT NOT NULL CHECK(state IN ('reading','observed','unavailable')),
    proof TEXT NOT NULL,
    finished_by TEXT REFERENCES rounds(id),
    FOREIGN KEY(origin, event) REFERENCES attempts(round_id, event_id)
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL REFERENCES rounds(id),
    target TEXT NOT NULL,
    key TEXT NOT NULL,
    created REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    proof TEXT NOT NULL DEFAULT '',
    updated REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_attempt ON actions(target, key) WHERE state!='absent';
-- 同一写入权下的施工日志。保留已核准前缀以及上次观察到的完整行，防止截断清除在途动作。
CREATE TABLE IF NOT EXISTS desktop_receipts (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    resolved INTEGER NOT NULL CHECK(resolved >= 0),
    seen INTEGER NOT NULL CHECK(seen >= resolved),
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    body TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS hold (
    topic TEXT PRIMARY KEY,
    baseline TEXT NOT NULL
);
-- 一个项目最多有一次施工交接。注册与投递同一事务，接手凭证引用已提交的轮次。
CREATE TABLE IF NOT EXISTS handover (
    slot INTEGER PRIMARY KEY CHECK(slot=1),
    event INTEGER NOT NULL UNIQUE REFERENCES events(id),
    evidence TEXT NOT NULL,
    subjects TEXT NOT NULL
);

-- 研究回执沿用原事件和尝试。只有保存核准结果后才允许核销原事件。
CREATE TABLE IF NOT EXISTS junshi_results (
    round_id TEXT PRIMARY KEY REFERENCES rounds(id),
    event_id INTEGER NOT NULL REFERENCES events(id),
    result TEXT,
    FOREIGN KEY (round_id, event_id) REFERENCES attempts(round_id, event_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_junshi_result ON junshi_results(event_id)
    WHERE result IS NOT NULL;
