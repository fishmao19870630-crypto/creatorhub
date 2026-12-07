import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

import app.db as db
from app import human_actions
from app import notification_events as events
from app.models import NotificationChannel


class NotificationEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.previous_engine = db._engine
        self.previous_store = events._STORE
        self.previous_human_store = human_actions._STORE
        events._STORE = Path(self.tmp.name) / "deliveries.sqlite3"
        human_actions._STORE = Path(self.tmp.name) / "human.json"
        db.init_db(str(Path(self.tmp.name) / "app.db"))
        with db.get_session() as session:
            channel = NotificationChannel(type="smtp", config="{}")
            session.add(channel)
            session.commit()
            session.refresh(channel)
            self.channel_id = channel.id

    def tearDown(self):
        db._engine.dispose()
        db._engine = self.previous_engine
        events._STORE = self.previous_store
        human_actions._STORE = self.previous_human_store
        self.tmp.cleanup()

    def test_default_subscriptions_and_persistent_dedup(self):
        self.assertEqual(events.enqueue_event("p:1", "发布成功", "正文"), 1)
        self.assertEqual(events.enqueue_event("p:1", "发布成功", "正文"), 0)
        self.assertEqual(events.enqueue_event("i:1", "评论", "正文", category="interactions"), 0)
        with patch.object(events, "send_one", AsyncMock(return_value=(True, "ok"))) as sender:
            self.assertEqual(asyncio.run(events.flush_pending()), 1)
            self.assertEqual(asyncio.run(events.flush_pending()), 0)
            sender.assert_awaited_once()
        self.assertEqual(events.enqueue_event("p:1", "发布成功", "正文"), 0)

    def test_failure_is_bounded_and_redacted(self):
        with db.get_session() as session:
            channel = session.get(NotificationChannel, self.channel_id)
            channel.config = json.dumps({"password": "private-secret"})
            session.add(channel)
            session.commit()
        events.enqueue_event("p:2", "发布失败", "正文")
        with patch.object(events, "send_one", AsyncMock(return_value=(False, "private-secret"))) as sender:
            for _ in range(5):
                with events._connect() as conn:
                    conn.execute("UPDATE deliveries SET next_at=0")
                asyncio.run(events.flush_pending())
            self.assertEqual(sender.await_count, 3)
        with events._connect() as conn:
            row = conn.execute("SELECT * FROM deliveries").fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertNotIn("private-secret", row["error"])

    def test_count_baseline_ignores_history_and_survives_changes(self):
        self.assertIsNone(events.observe_count("likes:1", 100))
        self.assertIsNone(events.observe_count("likes:1", 100))
        self.assertEqual(events.observe_count("likes:1", 102), (100, 3))
        self.assertIsNone(events.observe_count("likes:1", 99))
        self.assertEqual(events.observe_count("likes:1", 102), (99, 5))

    def test_interaction_independent_switches(self):
        for subtype in ("comments", "replies", "followers", "likes"):
            self.assertFalse(events.subscribed({}, "interactions", subtype))
            self.assertFalse(events.subscribed({"event_interactions": False}, "interactions", subtype))
            self.assertTrue(events.subscribed({"event_interactions": True}, "interactions", subtype))
            self.assertFalse(events.subscribed({"event_interactions": True,
                                               f"interaction_{subtype}": False},
                                              "interactions", subtype))
        self.assertFalse(events.subscribed({"event_interactions": "false"}, "interactions"))

    def test_comment_and_reply_are_separate_events(self):
        from app.engine.monitor import MonitorEngine
        comments = [
            {"comment_id": "c1", "text": "评论", "reply_to": ""},
            {"comment_id": "c2", "text": "子回复", "reply_to": "c1"},
        ]
        with patch("app.engine.monitor.schedule_event") as sender:
            asyncio.run(MonitorEngine._notify_comments(
                SimpleNamespace(), "作者", "作品", comments,
                platform="xhs", watch_id=2, aweme_id="note"))
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sender.call_args_list[0].kwargs["subtype"], "comments")
        self.assertEqual(sender.call_args_list[1].kwargs["subtype"], "replies")
        self.assertEqual(sender.call_args_list[1].args[0], "comment:xhs:2:note:c2")

    def test_publish_result_uses_uncertain_not_failure_wording(self):
        from app.engine.monitor import MonitorEngine
        from app.models import PublishTask
        with db.get_session() as session:
            task = PublishTask(platform="douyin", status="publishing")
            session.add(task)
            session.commit()
            session.refresh(task)
            tid = task.id
        engine = SimpleNamespace(risk=SimpleNamespace(record_success=Mock(), record_failure=Mock()))
        with patch("app.engine.monitor.schedule_event") as sender:
            asyncio.run(MonitorEngine._finish_publish(
                engine, tid, False, "", "write_uncertain:等待短信验证", platform="douyin"))
        self.assertEqual(sender.call_args.args[0], f"publish:{tid}:uncertain")
        self.assertIn("待人工核对", sender.call_args.args[1])
        engine.risk.record_failure.assert_not_called()

    def test_confirmed_done_wins_over_late_failure(self):
        from app.engine.monitor import MonitorEngine
        from app.models import PublishTask
        with db.get_session() as session:
            task = PublishTask(platform="douyin", status="done", result_url="confirmed-result",
                               error="user_confirmation")
            session.add(task)
            session.commit()
            session.refresh(task)
            tid = task.id
        engine = SimpleNamespace(risk=SimpleNamespace(record_success=Mock(), record_failure=Mock()))
        with patch("app.engine.monitor.schedule_event") as sender:
            result = asyncio.run(MonitorEngine._finish_publish(
                engine, tid, False, "", "late error", platform="douyin"))
        self.assertTrue(result["ok"])
        self.assertEqual(result["url"], "confirmed-result")
        sender.assert_not_called()
        engine.risk.record_failure.assert_not_called()
        with db.get_session() as session:
            self.assertEqual(session.get(PublishTask, tid).status, "done")

    def test_smtp_is_not_cancelled_by_short_wait_for(self):
        events.enqueue_event("smtp:1", "标题", "正文")
        with patch.object(events, "send_one", AsyncMock(return_value=(True, "ok"))) as sender:
            with patch.object(events.asyncio, "wait_for", side_effect=AssertionError("SMTP不应短超时取消")):
                self.assertEqual(asyncio.run(events.flush_pending()), 1)
            sender.assert_awaited_once()

    def test_sending_lease_retains_recent_smtp_and_recovers_old(self):
        import time
        events.enqueue_event("smtp:lease", "标题", "正文")
        with events._connect() as conn:
            conn.execute("UPDATE deliveries SET status='sending',updated_at=?", (time.time() - 120,))
        with patch.object(events, "send_one", AsyncMock(return_value=(True, "ok"))) as sender:
            self.assertEqual(asyncio.run(events.flush_pending()), 0)
            sender.assert_not_awaited()
            with events._connect() as conn:
                conn.execute("UPDATE deliveries SET updated_at=?", (time.time() - 901,))
            self.assertEqual(asyncio.run(events.flush_pending()), 1)

    def test_old_broadcasts_exclude_smtp(self):
        import inspect
        from app.engine.monitor import MonitorEngine
        for fn in (MonitorEngine._eval_work_health, MonitorEngine._notify_danmaku,
                   MonitorEngine._notify_new):
            self.assertIn('if c.type != "smtp"', inspect.getsource(fn))

    def test_human_pending_dedup_and_notification_after_lock(self):
        calls = []
        def collect(*args, **kwargs):
            self.assertTrue(human_actions._LOCK.acquire(blocking=False))
            human_actions._LOCK.release()
            calls.append(args[0])
        with patch.object(events, "schedule_event", side_effect=collect):
            first = human_actions.push("verify", "需要短信验证", account_id=8, task_id=1)
            second = human_actions.push("verify", "需要短信验证", account_id=8, task_id=1)
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(len(human_actions.list_rows()), 1)
            human_actions.resolve(first["id"])
            third = human_actions.push("verify", "需要短信验证", account_id=8, task_id=1)
            self.assertNotEqual(first["id"], third["id"])
        self.assertEqual(calls[0], calls[1])


if __name__ == "__main__":
    unittest.main()
