import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from app.engine import monitor
from app.models import CommentRecord, DouyinAccount
from app.platforms.bilibili.api import BiliApiError, BiliClient


class BiliOwnCommentsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(self.db)
        self.session_patch = patch.object(monitor, "get_session", lambda: Session(self.db))
        self.session_patch.start()
        self.engine = object.__new__(monitor.MonitorEngine)
        self.engine.browser = None
        self.engine.cfg = SimpleNamespace(engine=SimpleNamespace(user_agent="test", request_timeout_seconds=1))
        self.engine._proxy_bad = lambda account: False
        with Session(self.db) as session:
            account = DouyinAccount(platform="bilibili", uid="123", status="active",
                                    cookie="SESSDATA=secret; DedeUserID=123")
            session.add(account)
            session.commit()
            session.refresh(account)
            self.account_id = account.id
            session.add(CommentRecord(platform="douyin", watch_id=0, aweme_id="BV0000000001", comment_id="1"))
            session.commit()

    def tearDown(self):
        self.session_patch.stop()
        self.db.dispose()

    async def sync(self, *, nav=None, video=None, error=None):
        nav = {"isLogin": True, "mid": 123} if nav is None else nav
        video = {"aid": "456", "owner_mid": "123"} if video is None else video
        with patch.object(BiliClient, "nav_info", AsyncMock(return_value=nav)), \
                patch.object(BiliClient, "video_info", AsyncMock(return_value=video)), \
                patch.object(BiliClient, "comments", AsyncMock(return_value=[{"rpid": 1, "content": {"message": "评论"}}], side_effect=error)) as comments:
            result = await self.engine._sync_work_comments_locked(self.account_id, "bilibili", "BV0000000001", "")
        return result, comments

    async def test_native_without_browser_and_platform_scoped_dedup(self):
        result, comments = await self.sync()
        self.assertEqual((result["ok"], result["added"], result["source"]), (True, 1, "api"))
        comments.assert_awaited_once_with("456", max_pages=3)
        result, _ = await self.sync()
        self.assertEqual(result["added"], 0)
        with Session(self.db) as session:
            self.assertEqual(len(session.exec(select(CommentRecord)).all()), 2)

    async def test_identity_and_ownership_mismatch_never_reads_comments(self):
        for options in [{"nav": {"isLogin": True, "mid": 999}},
                        {"video": {"aid": "456", "owner_mid": "999"}},
                        {"video": {"owner_mid": "123"}}, {"nav": {}}]:
            result, comments = await self.sync(**options)
            self.assertFalse(result["ok"])
            comments.assert_not_awaited()

    async def test_platform_mismatch_rejected_before_browser(self):
        result = await self.engine._sync_work_comments_locked(self.account_id, "douyin", "1", "")
        self.assertFalse(result["ok"])
        self.assertIn("平台不匹配", result["error"])

    async def test_unexpected_error_is_redacted(self):
        result, _ = await self.sync(error=ValueError("SESSDATA=secret"))
        self.assertFalse(result["ok"])
        self.assertNotIn("secret", str(result["error"]))
        self.assertEqual(result["error"].category, "business")

    async def test_risk_error_preserves_structure_and_no_partial_write(self):
        error = BiliApiError("安全风控错误", status_code=412)
        result, _ = await self.sync(error=error)
        self.assertIs(result["error"], error)
        self.assertEqual(result["error"].category, "risk")
        with Session(self.db) as session:
            self.assertEqual(len(session.exec(select(CommentRecord)).all()), 1)
