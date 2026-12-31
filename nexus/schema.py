"""增量表，不改写旧清单、订阅或群偏好。"""

EXTENSIONS = """
CREATE TABLE IF NOT EXISTS feed_baseline (
    sub_id INTEGER PRIMARY KEY REFERENCES subscriptions(id) ON DELETE CASCADE,
    url TEXT NOT NULL, checked REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS air_baseline (
    watch_id INTEGER PRIMARY KEY REFERENCES watchlist(id) ON DELETE CASCADE,
    subject_id INTEGER NOT NULL, last_day TEXT NOT NULL, known TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_facts (
    umo TEXT NOT NULL, source TEXT NOT NULL, uid TEXT NOT NULL, subject_id INTEGER NOT NULL,
    title TEXT NOT NULL, episode REAL NOT NULL, original REAL NOT NULL,
    revision INTEGER NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL,
    PRIMARY KEY(umo,source,uid)
);
CREATE INDEX IF NOT EXISTS idx_facts_session ON episode_facts(umo,subject_id,at);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL, target TEXT NOT NULL, owner TEXT NOT NULL,
    channel TEXT NOT NULL, source_id INTEGER NOT NULL, subject_id INTEGER NOT NULL,
    kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
    state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL,
    created REAL NOT NULL, updated REAL NOT NULL,
    UNIQUE(event_key,target)
);
CREATE INDEX IF NOT EXISTS idx_outbox ON deliveries(state,next_at);
CREATE INDEX IF NOT EXISTS idx_delivery_target ON deliveries(target,id);
CREATE INDEX IF NOT EXISTS idx_delivery_origin ON deliveries(owner,channel,source_id);
CREATE TABLE IF NOT EXISTS personal_accounts (
    member TEXT PRIMARY KEY, bgm_id INTEGER NOT NULL, username TEXT NOT NULL,
    nickname TEXT NOT NULL, synced REAL NOT NULL, error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS personal_list (
    member TEXT NOT NULL, subject_id INTEGER NOT NULL, title TEXT NOT NULL,
    progress INTEGER NOT NULL, total INTEGER NOT NULL, status TEXT NOT NULL, rating INTEGER NOT NULL,
    source TEXT NOT NULL, changed REAL NOT NULL, synced REAL NOT NULL,
    PRIMARY KEY(member,subject_id,source)
);
CREATE TABLE IF NOT EXISTS personal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, member TEXT NOT NULL, subject_id INTEGER NOT NULL,
    title TEXT NOT NULL, old_progress INTEGER NOT NULL, progress INTEGER NOT NULL,
    source TEXT NOT NULL, at REAL NOT NULL, observed REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_personal_week ON personal_events(member,at);
CREATE TABLE IF NOT EXISTS weekly_targets (
    member TEXT NOT NULL, umo TEXT NOT NULL, enabled_at REAL NOT NULL,
    PRIMARY KEY(member,umo)
);
CREATE TABLE IF NOT EXISTS group_directory (
    umo TEXT PRIMARY KEY, name TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, umo TEXT NOT NULL, category TEXT NOT NULL,
    row_id INTEGER NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL,
    at REAL NOT NULL, undone INTEGER NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS sub_source_reset AFTER UPDATE OF url ON subscriptions
WHEN OLD.url != NEW.url
BEGIN
    DELETE FROM feed_baseline WHERE sub_id=OLD.id;
    UPDATE subscriptions SET last_checked=0,last_item='',error='' WHERE id=OLD.id;
    UPDATE deliveries SET state='silent',body='',reason='已换源'
       WHERE channel='rss' AND source_id=OLD.id AND state IN ('pending','retry','digest','review');
END;
CREATE TRIGGER IF NOT EXISTS sub_rebound AFTER UPDATE OF subject_id ON subscriptions
WHEN OLD.subject_id != NEW.subject_id
BEGIN
    UPDATE deliveries SET state='silent',body='',reason='条目关联已更改'
       WHERE channel='rss' AND source_id=OLD.id AND state IN ('pending','retry','digest','review');
END;
CREATE TRIGGER IF NOT EXISTS sub_deleted AFTER DELETE ON subscriptions
BEGIN
    UPDATE deliveries SET state='silent',body='',reason='已退订'
       WHERE channel='rss' AND source_id=OLD.id AND state IN ('pending','retry','digest','review');
END;
CREATE TRIGGER IF NOT EXISTS sub_paused AFTER UPDATE OF enabled ON subscriptions
WHEN NEW.enabled=0
BEGIN
    UPDATE deliveries SET state='silent',body='',reason='已暂停'
       WHERE channel='rss' AND source_id=NEW.id AND state IN ('pending','retry','digest','review');
END;
CREATE TRIGGER IF NOT EXISTS watch_removed AFTER DELETE ON watchlist
BEGIN
    UPDATE deliveries SET state='silent',body='',reason='已移出追番'
       WHERE channel='watch' AND source_id=OLD.id AND state IN ('pending','retry','digest','review');
END;
CREATE TRIGGER IF NOT EXISTS watch_paused AFTER UPDATE OF status,subject_id ON watchlist
WHEN NEW.status!='watching' OR OLD.subject_id!=NEW.subject_id
BEGIN
    DELETE FROM air_baseline WHERE watch_id=NEW.id;
    UPDATE deliveries SET state='silent',body='',reason='已停止追番或更换条目'
       WHERE channel='watch' AND source_id=NEW.id AND state IN ('pending','retry','digest','review');
END;
"""
