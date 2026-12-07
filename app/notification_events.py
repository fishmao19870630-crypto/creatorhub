"""通知事件出站队列：业务键去重、逐渠道持久化、有限重试。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
import sqlite3
import threading
import time
from pathlib import Path

from sqlmodel import select

from .db import get_session
from .models import NotificationChannel
from .notification_config import parse_config, redact_detail
from .notifier import send_one

log = logging.getLogger("creatorhub.notifications")
_STORE: Path | None = None
_LOCK = threading.Lock()
_WORKER: asyncio.Task | None = None
_MAX_ATTEMPTS = 3


def _path() -> Path:
    if _STORE is not None:
        return _STORE
    from .config import load_config
    return Path(load_config().db_path).parent / "notification_deliveries.sqlite3"


@contextmanager
def _connect():
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS deliveries (
        id INTEGER PRIMARY KEY, event_key TEXT NOT NULL, channel_id INTEGER NOT NULL,
        category TEXT NOT NULL, subtype TEXT NOT NULL, title TEXT NOT NULL,
        body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, next_at REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL, error TEXT NOT NULL DEFAULT '',
        UNIQUE(event_key, channel_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS count_baselines (
        counter_key TEXT PRIMARY KEY, value INTEGER NOT NULL, revision INTEGER NOT NULL)""")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def observe_count(counter_key: str, value: int) -> tuple[int, int] | None:
    """独立数量水位；首次仅建基线，减少/回升也有不同稳定版本键。"""
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT value,revision FROM count_baselines WHERE counter_key=?",
                           (counter_key,)).fetchone()
        revision = row["revision"] + 1 if row else 1
        conn.execute("INSERT INTO count_baselines VALUES (?,?,?) ON CONFLICT(counter_key) "
                     "DO UPDATE SET value=excluded.value,revision=excluded.revision",
                     (counter_key, int(value), revision))
        return (row["value"], revision) if row and value > row["value"] else None


def subscribed(config: dict, category: str, subtype: str = "") -> bool:
    default = category in {"publish", "human"}
    if config.get(f"event_{category}", default) is not True:
        return False
    return (category != "interactions" or not subtype
            or config.get(f"interaction_{subtype}", True) is True)


def enqueue_event(event_key: str, title: str, text: str, *,
                  category: str = "publish", subtype: str = "",
                  platform: str = "", account_id: int | None = None) -> int:
    """只持久化当前订阅渠道；关闭互动期间不累积待发送历史。"""
    if category not in {"publish", "human", "interactions"}:
        raise ValueError("未知通知事件类别")
    with get_session() as session:
        ids = [row.id for row in session.exec(select(NotificationChannel).where(
            NotificationChannel.enabled == True)).all()  # noqa: E712
            if subscribed(parse_config(row.config), category, subtype)]
    if not ids:
        return 0
    prefix = " / ".join(value for value in [platform, f"账号 {account_id}" if account_id else ""] if value)
    body = f"{prefix}\n{text}" if prefix else text
    with _LOCK, _connect() as conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO deliveries "
            "(event_key,channel_id,category,subtype,title,body,updated_at) VALUES (?,?,?,?,?,?,?)",
            [(event_key, cid, category, subtype, title, body, time.time()) for cid in ids])
        return conn.total_changes - before


def schedule_flush() -> None:
    """至多一个异步批次；无事件循环时留给引擎下一次维护处理。"""
    global _WORKER
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _WORKER is None or _WORKER.done():
        _WORKER = loop.create_task(_flush_safely())


async def _flush_safely() -> None:
    try:
        await flush_pending()
    except Exception:
        log.warning("通知队列投递暂不可用，等待下次维护重试", exc_info=False)


def schedule_event(event_key: str, title: str, text: str, **kwargs) -> None:
    try:
        enqueue_event(event_key, title, text, **kwargs)
        schedule_flush()
    except Exception:
        # 通知失败不能改变发布/人工介入业务结果。
        log.warning("通知事件暂未写入，请检查通知队列", exc_info=False)


async def emit_event(event_key: str, title: str, text: str, **kwargs) -> None:
    schedule_event(event_key, title, text, **kwargs)


async def flush_pending(limit: int = 20) -> int:
    """单批最多20条/每条最多3次；900秒租约恢复，SMTP不保证恰好一次。"""
    now = time.time()
    with _LOCK, _connect() as conn:
        conn.execute("UPDATE deliveries SET status='failed' WHERE status='sending' AND updated_at < ?",
                     (now - 900,))
        rows = conn.execute(
            "SELECT * FROM deliveries WHERE status IN ('pending','failed') "
            "AND attempts < ? AND next_at <= ? ORDER BY id LIMIT ?",
            (_MAX_ATTEMPTS, now, max(1, min(int(limit), 20)))).fetchall()
    delivered = 0
    for row in rows:
        with _LOCK, _connect() as conn:
            claimed = conn.execute(
                "UPDATE deliveries SET status='sending', attempts=attempts+1, updated_at=? "
                "WHERE id=? AND status IN ('pending','failed') AND attempts < ?",
                (time.time(), row["id"], _MAX_ATTEMPTS)).rowcount
        if not claimed:
            continue
        with get_session() as session:
            channel = session.get(NotificationChannel, row["channel_id"])
            cfg = parse_config(channel.config) if channel else {}
            active = channel and channel.enabled and subscribed(cfg, row["category"], row["subtype"])
            kind = channel.type if channel else ""
        if not active:
            status, detail = "skipped", "渠道已删除、停用或取消订阅"
        else:
            try:
                if kind == "smtp":
                    # 线程中的 SMTP 不可被 asyncio 取消；等待其有限 socket 超时，
                    # 避免旧线程仍在发送时因为短超时重试而重复投递。
                    ok, detail = await send_one(kind, cfg, row["title"], row["body"])
                else:
                    ok, detail = await asyncio.wait_for(
                        send_one(kind, cfg, row["title"], row["body"]), timeout=25)
            except Exception:
                ok, detail = False, "通知发送超时或失败"
            status = "sent" if ok else "failed"
            detail = "" if ok else redact_detail(kind, cfg, detail)
            delivered += int(ok)
        with _LOCK, _connect() as conn:
            conn.execute(
                "UPDATE deliveries SET status=?,error=?,updated_at=?,next_at=? WHERE id=?",
                (status, detail, time.time(), time.time() + 60 * (row["attempts"] + 1), row["id"]))
    return delivered
