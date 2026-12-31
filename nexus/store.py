"""SQLite 持久层。

为什么是 stdlib 「sqlite3」 而不是 ORM / apscheduler jobstore / rdflib：追番表和订阅
表的数据量顶多几千行，引入重依赖只会让安装更容易失败。这里用单连接 + 线程锁，
所有调用都过 「asyncio.to_thread」，因此不会阻塞事件循环。

表结构靠 「PRAGMA user_version」 做版本迁移，升级插件不会丢数据。

Copyright (C) 2026 Whereis-Alice and AstrBot Plugin Authors.
Licensed under the GNU Affero General Public License v3.0 or later.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypeVar

from .constants import MAX_SUBSCRIPTIONS_PER_SESSION, MAX_WATCHLIST_PER_SESSION
from .models import Subscription, WatchItem
from .schema import EXTENSIONS

T = TypeVar("T")

SCHEMA_VERSION = 4

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    umo         TEXT    NOT NULL,
    subject_id  INTEGER NOT NULL DEFAULT 0,
    title       TEXT    NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'watching',
    progress    INTEGER NOT NULL DEFAULT 0,
    total       INTEGER NOT NULL DEFAULT 0,
    score       REAL    NOT NULL DEFAULT 0,
    cover       TEXT    NOT NULL DEFAULT '',
    weekday     INTEGER NOT NULL DEFAULT 0,
    note        TEXT    NOT NULL DEFAULT '',
    updated_at  REAL    NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_unique ON watchlist(umo, title);
CREATE INDEX IF NOT EXISTS idx_watch_umo ON watchlist(umo);

CREATE TABLE IF NOT EXISTS subscriptions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    umo           TEXT    NOT NULL,
    name          TEXT    NOT NULL,
    url           TEXT    NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    subject_id    INTEGER NOT NULL DEFAULT 0,
    keywords      TEXT    NOT NULL DEFAULT '',
    excludes      TEXT    NOT NULL DEFAULT '',
    last_checked  REAL    NOT NULL DEFAULT 0,
    last_item     TEXT    NOT NULL DEFAULT '',
    error         TEXT    NOT NULL DEFAULT '',
    created_at    REAL    NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sub_unique ON subscriptions(umo, name);
CREATE INDEX IF NOT EXISTS idx_sub_enabled ON subscriptions(enabled);

CREATE TABLE IF NOT EXISTS push_history (
    uid      TEXT    NOT NULL,
    umo      TEXT    NOT NULL DEFAULT '',
    at       REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (uid, umo)
);
CREATE INDEX IF NOT EXISTS idx_history_at ON push_history(at);

CREATE TABLE IF NOT EXISTS episode_history (
    umo         TEXT    NOT NULL DEFAULT '',
    sub_id      INTEGER NOT NULL DEFAULT 0,
    series_key  TEXT    NOT NULL,
    episode     TEXT    NOT NULL,
    revision    INTEGER NOT NULL DEFAULT 1,
    title       TEXT    NOT NULL DEFAULT '',
    at          REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (umo, sub_id, series_key, episode)
);
CREATE INDEX IF NOT EXISTS idx_episode_at ON episode_history(at);

CREATE TABLE IF NOT EXISTS session_prefs (
    umo    TEXT NOT NULL,
    key    TEXT NOT NULL,
    value  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (umo, key)
);

CREATE TABLE IF NOT EXISTS kv (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL DEFAULT '',
    at     REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS anirss_links (
    umo         TEXT    NOT NULL,
    ani_id      TEXT    NOT NULL,
    watch_id    INTEGER NOT NULL DEFAULT 0,
    sub_id      INTEGER NOT NULL DEFAULT 0,
    title       TEXT    NOT NULL DEFAULT '',
    updated_at  REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (umo, ani_id)
);
CREATE INDEX IF NOT EXISTS idx_anirss_umo ON anirss_links(umo);
"""


def _split(text: str) -> tuple[str, ...]:
    return tuple(part for part in (text or "").split("\u0000") if part)


def _join(values: Iterable[str]) -> str:
    """把一组词拼成一列落库。

    ⚠ 只丢掉纯空白的词，**不对词本身 strip**：排除项预设里的 「CR 」 靠尾部那个
    空格划边界（见 「nexus.excludes.blocked_by」），存库时抹掉，取出来就会在
    「Secret」「Sacred」 里误命中整集。用户手打的词在进入这里之前已经 strip 过。
    """
    return "\u0000".join(str(value) for value in values if str(value).strip())


class Store:
    """所有持久化状态的唯一归口。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    # -- 连接与迁移 ---------------------------------------------------------

    def _connection(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        self._conn = conn
        return conn

    def _migrate(self) -> None:
        conn = self._connection()
        current = int(conn.execute("PRAGMA user_version").fetchone()[0] or 0)
        if current > SCHEMA_VERSION:
            raise RuntimeError("数据库版本较新，请检查插件版本")
        with conn:
            conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + EXTENSIONS)
            if current < 4:
                conn.execute(
                    "INSERT OR IGNORE INTO feed_baseline SELECT id,url,last_checked FROM subscriptions "
                    "WHERE last_checked > 0 AND (error='' OR last_item!='')"
                )
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    async def atomic(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """在线程锁和同一写事务内运行。失败回滚，回调中不得执行网络请求。"""

        def _transaction() -> T:
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                return operation(conn)

        return await self._run(_transaction)

    async def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return await self._run(
            lambda: [dict(row) for row in self._connection().execute(sql, params)]
        )

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        return await self.atomic(lambda conn: conn.execute(sql, params).rowcount)

    async def initialize(self) -> None:
        await self._run(self._migrate)

    async def close(self) -> None:
        def _close() -> None:
            with self._lock:
                if self._conn is not None:
                    try:
                        self._conn.commit()
                        self._conn.close()
                    except Exception:  # noqa: BLE001 # pragma: no cover - 关库失败无所谓
                        pass
                    self._conn = None

        await self._run(_close)

    async def _run(self, func: Callable[[], T]) -> T:
        def _guarded() -> T:
            with self._lock:
                try:
                    return func()
                except Exception:
                    if self._conn is not None and self._conn.in_transaction:
                        self._conn.rollback()
                    raise

        return await asyncio.to_thread(_guarded)

    # -- 追番清单 -----------------------------------------------------------

    async def upsert_watch(self, item: WatchItem, *, create_only: bool = False) -> WatchItem:
        """写入或更新一行追番记录。

        认领关系优先：「item.id」 非零时按 id 落库（连标题一起改），
        这样外部改过标题（比如 ani-rss 同步过来的日文名换成中文名）也不会
        再插出一条重复记录；id 为 0 时才退回按 (会话, 标题) 找同名行。
        """

        def _work() -> WatchItem:
            conn = self._connection()
            now = time.time()
            if create_only and item.subject_id:
                prior = conn.execute(
                    "SELECT * FROM watchlist WHERE umo=? AND subject_id=? LIMIT 1",
                    (item.umo, item.subject_id),
                ).fetchone()
                if prior:
                    return _watch_from_row(prior)
            target = 0
            if item.id:
                owned = conn.execute(
                    "SELECT id FROM watchlist WHERE id=? AND umo=?", (item.id, item.umo)
                ).fetchone()
                if owned is not None:
                    target = int(owned["id"])
            clash = conn.execute(
                "SELECT * FROM watchlist WHERE umo=? AND title=?", (item.umo, item.title)
            ).fetchone()
            clash_id = int(clash["id"]) if clash is not None else 0
            if not target:
                if (
                    clash_id
                    and item.subject_id
                    and clash["subject_id"]
                    and item.subject_id != clash["subject_id"]
                ):
                    raise ValueError("同名条目指向另一季，请先核对条目或使用不同名称")
                if create_only and clash is not None:
                    return _watch_from_row(clash)
                target = clash_id
            elif clash_id and clash_id != target:
                raise ValueError("该名称已由另一条追番使用，已保留两条记录")
            if not target:
                count = conn.execute(
                    "SELECT COUNT(*) FROM watchlist WHERE umo=?", (item.umo,)
                ).fetchone()[0]
                if count >= MAX_WATCHLIST_PER_SESSION:
                    raise ValueError(
                        f"这个会话的追番清单已经有 {count} 部，超出上限 "
                        f"{MAX_WATCHLIST_PER_SESSION} 部，先清理一些再加吧"
                    )
                cursor = conn.execute(
                    "INSERT INTO watchlist"
                    "(umo, subject_id, title, status, progress, total, score, cover,"
                    " weekday, note, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        item.umo,
                        item.subject_id,
                        item.title,
                        item.status,
                        item.progress,
                        item.total,
                        item.score,
                        item.cover,
                        item.weekday,
                        item.note,
                        now,
                    ),
                )
                new_id = int(cursor.lastrowid or 0)
            else:
                new_id = target
                conn.execute(
                    "UPDATE watchlist SET subject_id=?, title=?, status=?, progress=?, total=?,"
                    " score=?, cover=?, weekday=?, note=?, updated_at=? WHERE id=?",
                    (
                        item.subject_id,
                        item.title,
                        item.status,
                        item.progress,
                        item.total,
                        item.score,
                        item.cover,
                        item.weekday,
                        item.note,
                        now,
                        new_id,
                    ),
                )
            conn.commit()
            item.id = new_id
            item.updated_at = now
            return item

        return await self._run(_work)

    async def list_watch(self, umo: str = "", *, status: str = "") -> list[WatchItem]:
        def _work() -> list[WatchItem]:
            conn = self._connection()
            clauses, params = [], []
            if umo:
                clauses.append("umo=?")
                params.append(umo)
            if status:
                clauses.append("status=?")
                params.append(status)
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM watchlist{where} ORDER BY status, weekday, updated_at DESC",
                params,
            ).fetchall()
            return [_watch_from_row(row) for row in rows]

        return await self._run(_work)

    async def find_watch(self, umo: str, title: str) -> WatchItem | None:
        def _work() -> WatchItem | None:
            conn = self._connection()
            row = conn.execute(
                "SELECT * FROM watchlist WHERE umo=? AND title=? LIMIT 1", (umo, title)
            ).fetchone()
            if row is None and title.isdecimal():
                row = conn.execute(
                    "SELECT * FROM watchlist WHERE umo=? AND subject_id=?", (umo, int(title))
                ).fetchone()
            if row is None and title and not title.isdecimal():
                matches = conn.execute(
                    "SELECT * FROM watchlist WHERE umo=? AND instr(lower(title),lower(?))>0 LIMIT 2",
                    (umo, title),
                ).fetchall()
                row = matches[0] if len(matches) == 1 else None
            return _watch_from_row(row) if row else None

        return await self._run(_work)

    async def update_watch(self, watch_id: int, **fields: Any) -> bool:
        allowed = {
            "status",
            "progress",
            "total",
            "score",
            "cover",
            "weekday",
            "note",
            "subject_id",
            "title",
        }
        payload = {key: value for key, value in fields.items() if key in allowed}
        if not payload:
            return False

        def _work() -> bool:
            conn = self._connection()
            assignments = ", ".join(f"{key}=?" for key in payload)
            values = [*payload.values(), time.time(), watch_id]
            cursor = conn.execute(
                f"UPDATE watchlist SET {assignments}, updated_at=? WHERE id=?", values
            )
            conn.commit()
            return cursor.rowcount > 0

        return await self._run(_work)

    async def delete_watch(self, watch_id: int) -> bool:
        def _work() -> bool:
            conn = self._connection()
            cursor = conn.execute("DELETE FROM watchlist WHERE id=?", (watch_id,))
            conn.commit()
            return cursor.rowcount > 0

        return await self._run(_work)

    # -- RSS 订阅 -----------------------------------------------------------

    async def add_subscription(
        self, sub: Subscription, *, create_only: bool = False
    ) -> Subscription:
        def _work() -> Subscription:
            conn = self._connection()
            count = conn.execute(
                "SELECT COUNT(*) FROM subscriptions WHERE umo=?", (sub.umo,)
            ).fetchone()[0]
            existing = conn.execute(
                "SELECT * FROM subscriptions WHERE umo=? AND name=?", (sub.umo, sub.name)
            ).fetchone()
            if existing is not None:
                if (
                    existing["subject_id"]
                    and sub.subject_id
                    and existing["subject_id"] != sub.subject_id
                ):
                    raise ValueError("同名订阅已关联另一条目，请先核对")
                if create_only:
                    return _sub_from_row(existing)
            if existing is None and count >= MAX_SUBSCRIPTIONS_PER_SESSION:
                raise ValueError(
                    f"这个会话已经有 {count} 条订阅，超出上限 {MAX_SUBSCRIPTIONS_PER_SESSION} 条"
                )
            now = time.time()
            if existing is None:
                cursor = conn.execute(
                    "INSERT INTO subscriptions"
                    "(umo, name, url, enabled, subject_id, keywords, excludes,"
                    " last_checked, last_item, error, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        sub.umo,
                        sub.name,
                        sub.url,
                        int(sub.enabled),
                        sub.subject_id,
                        _join(sub.keywords),
                        _join(sub.excludes),
                        sub.last_checked,
                        sub.last_item,
                        sub.error,
                        now,
                    ),
                )
                sub.id = int(cursor.lastrowid or 0)
            else:
                sub.id = int(existing["id"])
                conn.execute(
                    "UPDATE subscriptions SET url=?, enabled=?, subject_id=?, keywords=?,"
                    " excludes=?, error='' WHERE id=?",
                    (
                        sub.url,
                        int(sub.enabled),
                        sub.subject_id,
                        _join(sub.keywords),
                        _join(sub.excludes),
                        sub.id,
                    ),
                )
            conn.commit()
            sub.created_at = now
            return sub

        return await self._run(_work)

    async def list_subscriptions(
        self, umo: str = "", *, enabled_only: bool = False
    ) -> list[Subscription]:
        def _work() -> list[Subscription]:
            conn = self._connection()
            clauses, params = [], []
            if umo:
                clauses.append("umo=?")
                params.append(umo)
            if enabled_only:
                clauses.append("enabled=1")
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM subscriptions{where} ORDER BY umo, name", params
            ).fetchall()
            return [_sub_from_row(row) for row in rows]

        return await self._run(_work)

    async def find_subscription(self, umo: str, name: str) -> Subscription | None:
        def _work() -> Subscription | None:
            conn = self._connection()
            row = conn.execute(
                "SELECT * FROM subscriptions WHERE umo=? AND name=? LIMIT 1", (umo, name)
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM subscriptions WHERE umo=? AND (name LIKE ? OR url=?) LIMIT 1",
                    (umo, f"%{name}%", name),
                ).fetchone()
            return _sub_from_row(row) if row else None

        return await self._run(_work)

    async def set_subscription_state(
        self,
        sub_id: int,
        *,
        last_checked: float | None = None,
        last_item: str | None = None,
        error: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        payload: dict[str, Any] = {}
        if last_checked is not None:
            payload["last_checked"] = last_checked
        if last_item is not None:
            payload["last_item"] = last_item
        if error is not None:
            payload["error"] = error[:300]
        if enabled is not None:
            payload["enabled"] = int(enabled)
        if not payload:
            return

        def _work() -> None:
            conn = self._connection()
            assignments = ", ".join(f"{key}=?" for key in payload)
            conn.execute(
                f"UPDATE subscriptions SET {assignments} WHERE id=?",
                [*payload.values(), sub_id],
            )
            conn.commit()

        await self._run(_work)

    async def set_subscription_filters(
        self,
        sub_id: int,
        *,
        keywords: Iterable[str] | None = None,
        excludes: Iterable[str] | None = None,
    ) -> None:
        """单独改一条订阅的白名单 / 黑名单。

        跟 「set_subscription_state」 分开：那个方法管轮询状态（谁都能改），
        这个管用户意图（只该由指令和 WebUI 改），混在一起容易误伤。
        """
        payload: dict[str, Any] = {}
        if keywords is not None:
            payload["keywords"] = _join(tuple(keywords))
        if excludes is not None:
            payload["excludes"] = _join(tuple(excludes))
        if not payload:
            return

        def _work() -> None:
            conn = self._connection()
            assignments = ", ".join(f"{key}=?" for key in payload)
            conn.execute(
                f"UPDATE subscriptions SET {assignments} WHERE id=?",
                [*payload.values(), sub_id],
            )
            conn.commit()

        await self._run(_work)

    async def apply_excludes(self, umo: str, excludes: Iterable[str]) -> int:
        """把一份黑名单批量刷到某会话的全部订阅上，返回受影响条数。

        为什么要批量：「本会话排除项」是「这个群不想看繁体和 720p」这种会话级口味，
        改了之后老订阅也该跟着生效，否则用户还得逐条重订一遍。
        """
        words = _join(tuple(excludes))

        def _work() -> int:
            conn = self._connection()
            cursor = conn.execute("UPDATE subscriptions SET excludes=? WHERE umo=?", (words, umo))
            conn.commit()
            return int(cursor.rowcount or 0)

        return await self._run(_work)

    async def set_subscriptions_enabled(self, umo: str, enabled: bool) -> int:
        def _work() -> int:
            conn = self._connection()
            cursor = conn.execute(
                "UPDATE subscriptions SET enabled=? WHERE umo=?", (int(enabled), umo)
            )
            conn.commit()
            return cursor.rowcount

        return await self._run(_work)

    async def delete_subscription(self, sub_id: int) -> bool:
        def _work() -> bool:
            conn = self._connection()
            cursor = conn.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
            # 同集记账跟着订阅走：留着是死数据，而 「id」 是自增的，
            # 复用到同一个号时会让新订阅第一轮莫名少推几条。
            conn.execute("DELETE FROM episode_history WHERE sub_id=?", (sub_id,))
            conn.commit()
            return cursor.rowcount > 0

        return await self._run(_work)

    async def delete_subscriptions(self, umo: str) -> int:
        def _work() -> int:
            conn = self._connection()
            cursor = conn.execute("DELETE FROM subscriptions WHERE umo=?", (umo,))
            conn.execute("DELETE FROM episode_history WHERE umo=?", (umo,))
            conn.commit()
            return cursor.rowcount

        return await self._run(_work)

    # -- 推送去重 -----------------------------------------------------------

    async def seen(self, uid: str, umo: str = "") -> bool:
        def _work() -> bool:
            conn = self._connection()
            row = conn.execute(
                "SELECT 1 FROM push_history WHERE uid=? AND umo=? LIMIT 1", (uid, umo)
            ).fetchone()
            return row is not None

        return await self._run(_work)

    async def mark_seen(self, uids: Iterable[str], umo: str = "") -> int:
        rows = [(uid, umo, time.time()) for uid in dict.fromkeys(uids) if uid]
        if not rows:
            return 0

        def _work() -> int:
            conn = self._connection()
            conn.executemany(
                "INSERT OR REPLACE INTO push_history(uid, umo, at) VALUES (?,?,?)", rows
            )
            conn.commit()
            return len(rows)

        return await self._run(_work)

    async def filter_unseen(self, uids: Iterable[str], umo: str = "") -> list[str]:
        """一次查询筛出没推过的 uid —— 逐条查会把 IO 次数放大 N 倍。"""

        wanted = [uid for uid in dict.fromkeys(uids) if uid]
        if not wanted:
            return []

        def _work() -> list[str]:
            conn = self._connection()
            placeholders = ",".join("?" * len(wanted))
            rows = conn.execute(
                f"SELECT uid FROM push_history WHERE umo=? AND uid IN ({placeholders})",
                [umo, *wanted],
            ).fetchall()
            known = {row["uid"] for row in rows}
            return [uid for uid in wanted if uid not in known]

        return await self._run(_work)

    # -- 跨轮次的同集记账 ---------------------------------------------------

    async def recent_episodes(
        self, umo: str, sub_id: int, *, window_hours: float
    ) -> dict[tuple[str, str], int]:
        """取这条订阅在时间窗内推过的集，返回 「(作品键, 集数) -> 已推的修订号」。

        为什么必须落库而不是留在内存里：同一集的四个片源发布日期能跨两天，
        「哪一集推过了」 得跨轮询、跨重启都记得住，否则归并只在一次轮询内有效。
        """

        span = max(0.0, float(window_hours)) * 3600.0
        if span <= 0:
            return {}
        cutoff = time.time() - span

        def _work() -> dict[tuple[str, str], int]:
            conn = self._connection()
            rows = conn.execute(
                "SELECT series_key, episode, revision FROM episode_history "
                "WHERE umo=? AND sub_id=? AND at >= ?",
                (umo, int(sub_id), cutoff),
            ).fetchall()
            return {(row["series_key"], row["episode"]): int(row["revision"]) for row in rows}

        return await self._run(_work)

    async def remember_episodes(
        self, umo: str, sub_id: int, rows: Iterable[tuple[str, str, int, str]]
    ) -> int:
        """记下「这一集已经推过了」。入参为 「(作品键, 集数, 修订号, 标题)」。

        用 「INSERT OR REPLACE」 覆盖旧记录并刷新时间戳：推的是 v2 时要把修订号顶上去，
        时间戳也该按最新一次推送算 —— 窗口意义是「距离上次推这一集多久」。
        """

        now = time.time()
        payload = [
            (umo, int(sub_id), series, episode, int(rev), (title or "")[:300], now)
            for series, episode, rev, title in rows
            if series and episode
        ]
        if not payload:
            return 0

        def _work() -> int:
            conn = self._connection()
            conn.executemany(
                "INSERT OR REPLACE INTO episode_history"
                "(umo, sub_id, series_key, episode, revision, title, at) VALUES (?,?,?,?,?,?,?)",
                payload,
            )
            conn.commit()
            return len(payload)

        return await self._run(_work)

    async def prune_history(self, days: int) -> int:
        """清理过期的推送记录。两张表一起清 —— 漏掉哪张都会无限膨胀。"""

        cutoff = time.time() - max(1, days) * 86400

        def _work() -> int:
            conn = self._connection()
            cursor = conn.execute("DELETE FROM push_history WHERE at < ?", (cutoff,))
            removed = cursor.rowcount
            # 同集记账的窗口最长也就几天，跟 「rss_history_days」 共用同一条清理线足够。
            extra = conn.execute("DELETE FROM episode_history WHERE at < ?", (cutoff,))
            removed += extra.rowcount
            conn.execute(
                "DELETE FROM deliveries WHERE state IN ('accepted','silent') AND updated<?",
                (time.time() - 90 * 86400,),
            )
            conn.execute("DELETE FROM personal_events WHERE at<?", (time.time() - 400 * 86400,))
            conn.execute("DELETE FROM audit_changes WHERE at<?", (time.time() - 90 * 86400,))
            conn.commit()
            return removed

        return await self._run(_work)

    # -- 会话偏好 -----------------------------------------------------------

    async def get_pref(self, umo: str, key: str, default: str = "") -> str:
        def _work() -> str:
            conn = self._connection()
            row = conn.execute(
                "SELECT value FROM session_prefs WHERE umo=? AND key=?", (umo, key)
            ).fetchone()
            return row["value"] if row else default

        return await self._run(_work)

    async def set_pref(self, umo: str, key: str, value: str) -> None:
        def _work() -> None:
            conn = self._connection()
            conn.execute(
                "INSERT OR REPLACE INTO session_prefs(umo, key, value) VALUES (?,?,?)",
                (umo, key, value),
            )
            conn.commit()

        await self._run(_work)

    async def sessions_with_pref(self, key: str, value: str) -> list[str]:
        def _work() -> list[str]:
            conn = self._connection()
            rows = conn.execute(
                "SELECT umo FROM session_prefs WHERE key=? AND value=?", (key, value)
            ).fetchall()
            return [row["umo"] for row in rows]

        return await self._run(_work)

    async def all_prefs(self) -> list[dict[str, str]]:
        def _work() -> list[dict[str, str]]:
            conn = self._connection()
            rows = conn.execute("SELECT umo, key, value FROM session_prefs").fetchall()
            return [dict(row) for row in rows]

        return await self._run(_work)

    # -- ani-rss 同步记账 ----------------------------------------------------

    async def list_anirss_links(self, umo: str = "") -> list[dict[str, Any]]:
        """列出已经同步过的 ani-rss 条目。

        存在的意义是「认领」：同一部番第二次同步时要更新原来那行，而不是靠标题
        再猜一遍 —— 用户在 ani-rss 里改过标题（换成中文名）也照样对得上。
        """

        def _work() -> list[dict[str, Any]]:
            conn = self._connection()
            if umo:
                rows = conn.execute(
                    "SELECT umo, ani_id, watch_id, sub_id, title, updated_at"
                    " FROM anirss_links WHERE umo=? ORDER BY title",
                    (umo,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT umo, ani_id, watch_id, sub_id, title, updated_at"
                    " FROM anirss_links ORDER BY umo, title"
                ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(_work)

    async def remember_anirss_link(
        self, umo: str, ani_id: str, *, watch_id: int = 0, sub_id: int = 0, title: str = ""
    ) -> None:
        """记下「这条 ani-rss 订阅对应本地哪一行」。

        「watch_id」/「sub_id」 传 0 表示这一侧没建（比如只同步追番、不同步 RSS），
        已有的非零值不会被 0 覆盖，避免关掉某一侧同步时把记账擦掉。
        """

        if not umo or not ani_id:
            return

        def _work() -> None:
            conn = self._connection()
            conn.execute(
                "INSERT INTO anirss_links(umo, ani_id, watch_id, sub_id, title, updated_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(umo, ani_id) DO UPDATE SET"
                " watch_id=CASE WHEN excluded.watch_id=0 THEN anirss_links.watch_id"
                " ELSE excluded.watch_id END,"
                " sub_id=CASE WHEN excluded.sub_id=0 THEN anirss_links.sub_id"
                " ELSE excluded.sub_id END,"
                " title=excluded.title, updated_at=excluded.updated_at",
                (umo, ani_id, int(watch_id), int(sub_id), title, time.time()),
            )
            conn.commit()

        await self._run(_work)

    async def forget_anirss_link(self, umo: str, ani_id: str) -> bool:
        def _work() -> bool:
            conn = self._connection()
            cursor = conn.execute(
                "DELETE FROM anirss_links WHERE umo=? AND ani_id=?", (umo, ani_id)
            )
            conn.commit()
            return cursor.rowcount > 0

        return await self._run(_work)

    # -- KV（缓存快照、上次运行时间等） --------------------------------------

    async def kv_get(self, key: str, default: Any = None) -> Any:
        def _work() -> Any:
            conn = self._connection()
            row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row["value"])
            except (ValueError, TypeError):
                return default

        return await self._run(_work)

    async def kv_set(self, key: str, value: Any) -> None:
        blob = json.dumps(value, ensure_ascii=False)

        def _work() -> None:
            conn = self._connection()
            conn.execute(
                "INSERT OR REPLACE INTO kv(key, value, at) VALUES (?,?,?)",
                (key, blob, time.time()),
            )
            conn.commit()

        await self._run(_work)

    # -- 导入导出 -----------------------------------------------------------

    async def export_all(self, umo: str = "") -> dict[str, Any]:
        watch = await self.list_watch(umo)
        subs = await self.list_subscriptions(umo)
        prefs = await self.all_prefs()
        return {
            "version": SCHEMA_VERSION,
            "exported_at": time.time(),
            "scope": umo or "all",
            "watchlist": [
                {
                    "umo": item.umo,
                    "subject_id": item.subject_id,
                    "title": item.title,
                    "status": item.status,
                    "progress": item.progress,
                    "total": item.total,
                    "score": item.score,
                    "weekday": item.weekday,
                    "cover": item.cover,
                    "note": item.note,
                }
                for item in watch
            ],
            "subscriptions": [
                {
                    "umo": sub.umo,
                    "name": sub.name,
                    "url": sub.url,
                    "enabled": sub.enabled,
                    "subject_id": sub.subject_id,
                    "keywords": list(sub.keywords),
                    "excludes": list(sub.excludes),
                }
                for sub in subs
            ],
            "prefs": [pref for pref in prefs if not umo or pref["umo"] == umo],
        }

    async def import_all(
        self,
        payload: dict[str, Any],
        *,
        umo: str = "",
        strategy: str = "skip",
        preview: bool = False,
        changes: list[dict[str, str]] | None = None,
    ) -> dict[str, int]:
        """分享包只含群数据。默认跳过冲突，预览和应用运行同一事务。"""
        if strategy not in {"skip", "merge", "replace"}:
            raise ValueError("导入策略无效")

        def apply(conn: sqlite3.Connection) -> dict[str, int]:
            counters = {"watchlist": 0, "subscriptions": 0, "prefs": 0, "skipped": 0}
            conn.execute("SAVEPOINT import_preview")
            for section, column, limit in (
                ("watchlist", "title", MAX_WATCHLIST_PER_SESSION),
                ("subscriptions", "name", MAX_SUBSCRIPTIONS_PER_SESSION),
                ("prefs", "key", 0),
            ):
                table = "session_prefs" if section == "prefs" else section
                for raw in payload.get(section) or ():
                    if not isinstance(raw, dict):
                        counters["skipped"] += 1
                        continue
                    target = umo or str(raw.get("umo") or "").strip()
                    label = str(raw.get(column) or "").strip()
                    if not target or not label:
                        counters["skipped"] += 1
                        continue
                    prior = conn.execute(
                        f"SELECT * FROM {table} WHERE umo=? AND {column}=?", (target, label)
                    ).fetchone()
                    try:
                        sid = max(0, int(raw.get("subject_id") or 0))
                        if section == "watchlist":
                            if not prior and sid:
                                prior = conn.execute(
                                    "SELECT * FROM watchlist WHERE umo=? AND subject_id=?",
                                    (target, sid),
                                ).fetchone()
                                if prior:
                                    label = prior["title"]
                            data = {
                                "subject_id": sid,
                                "status": str(raw.get("status") or "watching"),
                                "progress": max(0, int(raw.get("progress") or 0)),
                                "total": max(0, int(raw.get("total") or 0)),
                                "score": float(raw.get("score") or 0),
                                "cover": str(raw.get("cover") or ""),
                                "weekday": int(raw.get("weekday") or 0),
                                "note": str(raw.get("note") or ""),
                                "updated_at": time.time(),
                            }
                        elif section == "subscriptions":
                            url = str(raw.get("url") or "").strip()
                            if not url.startswith(("https://", "http://")):
                                raise ValueError("无效地址")
                            data = {
                                "subject_id": sid,
                                "url": url,
                                "enabled": int(bool(raw.get("enabled", True))),
                                "keywords": _join(raw.get("keywords") or ()),
                                "excludes": _join(raw.get("excludes") or ()),
                            }
                        else:
                            data = {"value": str(raw.get("value") or "")}
                            if target != raw.get("umo") and label in {
                                "push_target",
                                "webhook_mode",
                                "webhook_selection",
                            }:
                                # 搬家只复制内容，不复制跨群路由。
                                counters["skipped"] += 1
                                continue
                    except (ValueError, TypeError, OverflowError):
                        counters["skipped"] += 1
                        continue
                    action = strategy if prior else "add"
                    if prior:
                        if limit and sid and prior["subject_id"] and prior["subject_id"] != sid:
                            action = "conflict"
                        elif strategy == "merge":
                            # 只补空白资料，绝不推进进度、启用订阅或修改来源。
                            data = {
                                k: v
                                for k, v in data.items()
                                if k
                                in {
                                    "subject_id",
                                    "cover",
                                    "note",
                                    "weekday",
                                    "total",
                                    "keywords",
                                    "excludes",
                                }
                                and v
                                and not prior[k]
                            }
                            if not data:
                                action = "skip"
                    elif (
                        limit
                        and conn.execute(
                            f"SELECT COUNT(*) FROM {table} WHERE umo=?", (target,)
                        ).fetchone()[0]
                        >= limit
                    ):
                        action = "limit"
                    if changes is not None:
                        changes.append(
                            {"umo": target, "section": section, "name": label, "action": action}
                        )
                    if action in {"skip", "conflict", "limit"}:
                        counters["skipped"] += 1
                        continue
                    if prior:
                        assigns = ",".join(f"{key}=?" for key in data)
                        conn.execute(
                            f"UPDATE {table} SET {assigns} WHERE umo=? AND {column}=?",
                            (*data.values(), target, label),
                        )
                    else:
                        if section == "subscriptions":
                            data["created_at"] = time.time()
                        columns = ",".join(data)
                        values = ",".join("?" for _ in data)
                        conn.execute(
                            f"INSERT INTO {table}(umo,{column},{columns}) VALUES(?,?,{values})",
                            (target, label, *data.values()),
                        )
                    counters[section] += 1
            if preview:
                conn.execute("ROLLBACK TO import_preview")
            conn.execute("RELEASE import_preview")
            return counters

        return await self.atomic(apply)

    # -- 统计 ---------------------------------------------------------------

    async def stats(self) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            conn = self._connection()

            def count(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0] or 0)

            size = self.path.stat().st_size if self.path.exists() else 0
            return {
                "watchlist": count("SELECT COUNT(*) FROM watchlist"),
                "watching": count("SELECT COUNT(*) FROM watchlist WHERE status='watching'"),
                "subscriptions": count("SELECT COUNT(*) FROM subscriptions"),
                "subscriptions_enabled": count(
                    "SELECT COUNT(*) FROM subscriptions WHERE enabled=1"
                ),
                "sessions": count("SELECT COUNT(DISTINCT umo) FROM subscriptions"),
                "history": count("SELECT COUNT(*) FROM push_history"),
                "anirss_links": count("SELECT COUNT(*) FROM anirss_links"),
                "db_bytes": size,
            }

        return await self._run(_work)


def _watch_from_row(row: sqlite3.Row) -> WatchItem:
    return WatchItem(
        id=int(row["id"]),
        umo=row["umo"],
        subject_id=int(row["subject_id"]),
        title=row["title"],
        status=row["status"],
        progress=int(row["progress"]),
        total=int(row["total"]),
        score=float(row["score"]),
        cover=row["cover"],
        weekday=int(row["weekday"]),
        note=row["note"],
        updated_at=float(row["updated_at"]),
    )


def _sub_from_row(row: sqlite3.Row) -> Subscription:
    return Subscription(
        id=int(row["id"]),
        umo=row["umo"],
        name=row["name"],
        url=row["url"],
        enabled=bool(row["enabled"]),
        subject_id=int(row["subject_id"]),
        keywords=_split(row["keywords"]),
        excludes=_split(row["excludes"]),
        last_checked=float(row["last_checked"]),
        last_item=row["last_item"],
        error=row["error"],
        created_at=float(row["created_at"]),
    )
