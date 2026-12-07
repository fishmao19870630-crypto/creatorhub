import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

import app.main as main
from app.browser import account_hub
from app.models import AccountWork, DouyinAccount
from app.platforms.bilibili.api import ARC_SEARCH_URL, NAV_URL, BiliApiError, BiliClient
from app.platforms.bilibili.works import fetch_bilibili_account_works

COOKIE = json.dumps({"cookies": [{"name": "SESSDATA", "value": "secret"},
                                   {"name": "DedeUserID", "value": "123"}]})


def payload(rows=None, count=0):
    return {"code": 0, "data": {"list": {"vlist": rows or []}, "page": {"count": count}}}


def video(index=1, **kwargs):
    return {"bvid": f"BV{index:010d}", "mid": 123, "title": "作品", "pic": "//example.test/a.jpg",
            "created": 1700000000, "play": 100, "comment": 2, "favorites": 3, **kwargs}


class BiliWorksTests(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, pages, *, nav=None, max_pages=5):
        responses = [{"code": 0, "data": {"isLogin": True, "mid": 123}} if nav is None else nav, *pages]
        with patch.object(BiliClient, "_ensure_buvid", AsyncMock()), \
                patch.object(BiliClient, "sign", AsyncMock(side_effect=lambda p: p)), \
                patch.object(BiliClient, "_raw_payload", AsyncMock(side_effect=responses)) as request:
            result = await fetch_bilibili_account_works(COOKIE, "123", max_pages=max_pages)
        return result, request

    async def test_normalization_and_empty(self):
        (items, error), request = await self.fetch([payload([video()], 1)])
        self.assertEqual(error, "")
        self.assertEqual(items[0]["item_id"], "BV0000000001")
        self.assertEqual(items[0]["cover_url"], "https://example.test/a.jpg")
        self.assertEqual((items[0]["play_count"], items[0]["collect_count"], items[0]["comment_count"]), (100, 3, 2))
        self.assertEqual(request.await_args_list[0].args[1], NAV_URL)
        self.assertEqual(request.await_args_list[1].args[1], ARC_SEARCH_URL)
        (items, error), _ = await self.fetch([payload()])
        self.assertEqual((items, error), ([], "empty"))

    async def test_bounded_pagination_and_deduplication(self):
        pages = [payload([video(i), video(i)], 9999) for i in range(1, 6)]
        (items, error), request = await self.fetch(pages, max_pages=999)
        self.assertEqual((len(items), error, request.await_count), (5, "", 6))
        self.assertEqual([c.kwargs["params"]["pn"] for c in request.await_args_list[1:]], [1, 2, 3, 4, 5])

    async def test_identity_mismatch(self):
        for nav, pages in [({"code": 0, "data": {"isLogin": True, "mid": 456}}, []),
                           (None, [payload([video(mid=456)], 1)])]:
            (items, error), _ = await self.fetch(pages, nav=nav)
            self.assertFalse(items)
            self.assertTrue(error.startswith("identity_mismatch:"))
        with patch.object(BiliClient, "_raw_payload", AsyncMock()) as request:
            result = await fetch_bilibili_account_works(COOKIE, "456")
            request.assert_not_awaited()
        self.assertTrue(result[1].startswith("identity_mismatch:"))

    async def test_auth_risk_failure_and_unknown_payload(self):
        for page, expected in [({"code": -101}, "auth:"), ({"code": -412}, "risk:"),
                               ({"code": -352}, "risk:"), ({}, "read_failure:"),
                               ({"code": 0, "data": {}}, "read_failure:"),
                               (payload([], 100), "read_failure:"),
                               (BiliApiError("SESSDATA=secret"), "read_failure:")]:
            (items, error), _ = await self.fetch([page])
            self.assertFalse(items)
            self.assertTrue(error.startswith(expected), error)
            self.assertNotIn("secret", error)
        (items, error), _ = await self.fetch([], nav={"code": 0, "data": {"isLogin": False}})
        self.assertTrue(error.startswith("auth:"))
        (items, error), _ = await self.fetch([], nav={"code": 0, "data": {}})
        self.assertTrue(error.startswith("read_failure:"))

    async def test_http_risk_and_missing_credentials(self):
        import httpx
        response = httpx.Response(412, request=httpx.Request("GET", ARC_SEARCH_URL))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as cause:
            error = BiliApiError("敏感原始错误")
            error.__cause__ = cause
        (items, err), _ = await self.fetch([error])
        self.assertFalse(items)
        self.assertTrue(err.startswith("risk:"))
        self.assertNotIn("敏感", err)
        self.assertTrue((await fetch_bilibili_account_works("", "123"))[1].startswith("auth:"))
        self.assertTrue((await fetch_bilibili_account_works(COOKIE, "sec_uid"))[1].startswith("missing_uid:"))

    async def test_mid_pagination_failure_not_partial_success(self):
        (items, error), _ = await self.fetch([payload([video()], 60), {"code": -412}])
        self.assertFalse(items)
        self.assertTrue(error.startswith("risk:"))

    async def test_unknown_platform_never_calls_douyin(self):
        with patch.object(account_hub, "fetch_videos", AsyncMock()) as fetch:
            result = await account_hub.fetch_account_works(None, None, "unknown", "123")
            fetch.assert_not_awaited()
        self.assertTrue(result[1].startswith("unsupported:"))


class BiliWorksRoutesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(self.db)
        self.session_patch = patch.object(main, "get_session", lambda: Session(self.db))
        self.session_patch.start()
        self.engine = SimpleNamespace(_proxy_bad=lambda a: False)
        async def guard(*args, **kwargs):
            return await args[3]()
        self.engine.guarded_read_pair = AsyncMock(side_effect=guard)
        self.patches = [patch.object(main, "engine", self.engine), patch.object(main, "browser", None)]
        for p in self.patches:
            p.start()
        with Session(self.db) as session:
            account = DouyinAccount(platform="bilibili", status="active", uid="123", douyin_id="display-only",
                                    sec_uid="123", cookie=COOKIE, proxy="http://proxy.test:8080")
            session.add(account)
            session.commit()
            session.refresh(account)
            self.id = account.id
            session.add(AccountWork(platform="bilibili", account_id=self.id, item_id="old", desc="保留"))
            session.add(AccountWork(platform="bilibili", account_id=self.id, item_id="BV0000000001", like_count=88, share_count=9))
            session.commit()

    async def asyncTearDown(self):
        await asyncio.gather(*main._platform_work_sync_tasks.values(), return_exceptions=True)
        main._platform_work_sync_jobs.clear()
        main._platform_work_sync_tasks.clear()
        for p in self.patches:
            p.stop()
        self.session_patch.stop()
        self.db.dispose()

    async def test_real_single_and_batch_to_network_boundary(self):
        responses = [{"code": 0, "data": {"isLogin": True, "mid": 123}}, payload([video()], 1)] * 2
        with patch.object(BiliClient, "_ensure_buvid", AsyncMock()), \
                patch.object(BiliClient, "sign", AsyncMock(side_effect=lambda p: p)), \
                patch.object(BiliClient, "_raw_payload", AsyncMock(side_effect=responses)), \
                patch.object(account_hub, "fetch_videos", AsyncMock()) as douyin:
            result = await main.sync_account_works(self.id)
            self.assertEqual((result["source"], result["added"]), ("api", 0))
            await main.start_platform_work_sync("bilibili")
            await main._platform_work_sync_tasks["bilibili"]
            job = await main.get_platform_work_sync("bilibili")
            self.assertEqual(job["succeeded"], 1)
            douyin.assert_not_awaited()
        self.assertEqual(self.engine.guarded_read_pair.await_count, 2)
        with Session(self.db) as session:
            works = {w.item_id: w for w in session.exec(select(AccountWork)).all()}
            self.assertEqual(set(works), {"old", "BV0000000001"})
            self.assertEqual((works["BV0000000001"].like_count, works["BV0000000001"].share_count), (88, 9))

    async def test_routes_classify_empty_auth_risk_and_failure(self):
        for err, reason in [("empty", "empty"), ("auth:logged_out:secret", "auth"),
                            ("risk:-412:secret", "risk"), ("read_failure:secret", "read_failure"),
                            ("", "read_failure")]:
            with patch.object(main, "fetch_account_works", AsyncMock(return_value=([], err))) as fetch:
                if reason == "empty":
                    result = await main.sync_account_works(self.id)
                    self.assertEqual(result["reason"], "empty")
                else:
                    with self.assertRaises(HTTPException) as context:
                        await main.sync_account_works(self.id)
                    self.assertEqual(context.exception.detail["reason"], reason)
                    self.assertNotIn("secret", str(context.exception.detail))
                self.assertEqual(fetch.await_args.args[3], "123")
                self.assertEqual(fetch.await_args.kwargs["proxy"], "http://proxy.test:8080")

    async def test_route_preserves_only_safe_error_diagnostics(self):
        with patch.object(main, "fetch_account_works", AsyncMock(return_value=([], "risk:verification_required:code=-412:status=412:secret"))):
            with self.assertRaises(HTTPException) as context:
                await main.sync_account_works(self.id)
        self.assertEqual(context.exception.detail["code"], -412)
        self.assertEqual(context.exception.detail["status"], 412)
        self.assertNotIn("secret", str(context.exception.detail))

    async def test_batch_preserves_failure_category(self):
        with patch.object(main, "fetch_account_works", AsyncMock(return_value=([], "risk:-412:secret"))):
            await main.start_platform_work_sync("bilibili")
            await main._platform_work_sync_tasks["bilibili"]
            job = await main.get_platform_work_sync("bilibili")
        self.assertEqual(job["failed"], 1)
        self.assertEqual(job["results"][0]["reason"], "risk")
        self.assertNotIn("secret", str(job))

    async def test_profile_refresh_rejects_missing_and_wrong_identity(self):
        for nav, expected in [({}, "read_failure:"), ({"isLogin": True, "mid": 456, "uname": "错号"}, "identity_mismatch:"),
                              ({"isLogin": False}, "auth:")]:
            with patch.object(BiliClient, "nav_info", AsyncMock(return_value=nav)):
                result, err = await main._enrich_account_profile(self.id, COOKIE, detailed=True)
            self.assertTrue(str(err).startswith(expected), str(err))
            with Session(self.db) as session:
                account = session.get(DouyinAccount, self.id)
                self.assertEqual(account.uid, "123")
                self.assertNotEqual(account.nickname, "错号")
                if expected != "auth:":
                    self.assertEqual(account.status, "active")
        with Session(self.db) as session:
            account = session.get(DouyinAccount, self.id)
            account.status = "active"
            session.add(account)
            session.commit()
        with patch.object(BiliClient, "nav_info", AsyncMock(return_value={"isLogin": True, "mid": 123, "uname": "本人"})):
            self.assertEqual(await main._enrich_account_profile(self.id, COOKIE), "ok")
        with Session(self.db) as session:
            self.assertEqual(session.get(DouyinAccount, self.id).nickname, "本人")

    async def test_real_guard_records_http412_risk_not_invalid_or_success(self):
        from contextlib import asynccontextmanager
        import app.risk as risk_module
        from app.engine.monitor import MonitorEngine
        from app.models import RiskEvent
        from app.risk import RiskController, RiskDecision
        from app.risk import OperationKind
        from copy import deepcopy
        config = deepcopy(main.cfg)
        config.risk_control.enabled = True
        risk = RiskController(config)
        @asynccontextmanager
        async def operation_guard(*args, **kwargs):
            yield
        engine = SimpleNamespace(risk=risk, _operation_guard=operation_guard)
        async def operation():
            return await fetch_bilibili_account_works(COOKIE, "123")
        error = BiliApiError("原始敏感异常", status_code=412)
        with patch.object(risk_module, "get_session", lambda: Session(self.db)), \
                patch.object(risk, "preflight", return_value=RiskDecision(True)), \
                patch.object(risk, "record_success", wraps=risk.record_success) as success, \
                patch.object(BiliClient, "_ensure_buvid", AsyncMock()), \
                patch.object(BiliClient, "_raw_payload", AsyncMock(side_effect=error)):
            _, err = await MonitorEngine.guarded_read_pair(engine, self.id, OperationKind.READ_LIGHT,
                                                          "bili-test", operation, empty_result=[])
            success.assert_not_called()
        self.assertIn("status=412", err)
        with Session(self.db) as session:
            self.assertEqual(session.get(DouyinAccount, self.id).status, "active")
            events = session.exec(select(RiskEvent).where(RiskEvent.account_id == self.id)).all()
            self.assertTrue(events)
            self.assertEqual(events[-1].outcome, "risk")

    async def test_uid_contract_and_conflicts(self):
        from app.platforms.bilibili.works import bilibili_account_uid
        self.assertEqual(bilibili_account_uid(SimpleNamespace(uid="123", sec_uid="123", douyin_id="wrong")), "123")
        self.assertEqual(bilibili_account_uid(SimpleNamespace(uid="", sec_uid="123")), "123")
        self.assertEqual(bilibili_account_uid(SimpleNamespace(uid="123", sec_uid="456")), "")
        with Session(self.db) as session:
            account = session.get(DouyinAccount, self.id)
            account.sec_uid = "456"
            session.add(account)
            session.commit()
        with self.assertRaises(HTTPException) as context:
            await main.sync_account_works(self.id)
        self.assertEqual(context.exception.detail["reason"], "identity_mismatch")
        self.engine.guarded_read_pair.assert_not_awaited()

    async def test_unsupported_paths_do_not_mutate_or_create_tasks(self):
        from app.models import AccountActionTask
        browser = SimpleNamespace(identity_for=AsyncMock(), open_headed=AsyncMock())
        with patch.object(main, "browser", browser), patch.object(main, "asyncio") as aio:
            for operation in (main.relogin_start, main._sync_follows_impl, main.sync_dm):
                with self.assertRaises(HTTPException) as context:
                    await operation(self.id)
                self.assertEqual(context.exception.detail["reason"], "unsupported_platform")
            body = main.ActionIn(account_id=self.id, action="follow", target_uid="456")
            with self.assertRaises(HTTPException):
                await main.create_account_action(body)
            await main._run_login("bili-offline", account_id=self.id, platform="douyin")
            aio.create_task.assert_not_called()
            browser.identity_for.assert_not_called()
            browser.open_headed.assert_not_called()
        with Session(self.db) as session:
            self.assertEqual(session.get(DouyinAccount, self.id).status, "active")
            self.assertEqual(session.exec(select(AccountActionTask)).all(), [])
        self.assertEqual(main.login_tasks.pop("bili-offline")["status"], "error")
        self.engine.guarded_read_pair.assert_not_awaited()

    async def test_browser_bili_dom_never_proves_auth(self):
        for url in ("https://passport.bilibili.com/login", "https://member.bilibili.com/platform/home"):
            page = SimpleNamespace(url=url, get_by_text=AsyncMock(), evaluate=AsyncMock())
            self.assertEqual(await main._opened_page_login_state(page, "bilibili"), "unconfirmed")
            page.get_by_text.assert_not_called()
            page.evaluate.assert_not_called()

    async def test_open_browser_reuse_keeps_bili_status_unconfirmed(self):
        page = SimpleNamespace(is_closed=lambda: False,
                               url="https://member.bilibili.com/platform/home",
                               bring_to_front=AsyncMock(), goto=AsyncMock())
        lease = SimpleNamespace(active=True, page=page)
        browser = SimpleNamespace(identity_for=lambda account: SimpleNamespace())
        main.open_browsers[self.id] = lease
        try:
            with patch.object(main, "browser", browser):
                result = await main.open_account_browser(self.id)
            self.assertEqual(result["login_state"], "unconfirmed")
            self.assertFalse(result["logged_out"])
            with Session(self.db) as session:
                self.assertEqual(session.get(DouyinAccount, self.id).status, "active")
        finally:
            main.open_browsers.pop(self.id, None)

    async def test_work_comments_filter_platform(self):
        from app.models import CommentRecord
        with Session(self.db) as session:
            work = session.exec(select(AccountWork).where(AccountWork.item_id == "old")).first()
            work_id = work.id
            for platform in ("bilibili", "douyin"):
                session.add(CommentRecord(platform=platform, watch_id=0, aweme_id="old", comment_id=platform, text=platform))
            session.commit()
        rows = await main.list_work_comments(work_id)
        self.assertEqual([row["text"] for row in rows], ["bilibili"])
