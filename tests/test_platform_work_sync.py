import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.main as main
from app.models import AccountWork, DouyinAccount


class PlatformWorkSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                poolclass=StaticPool)
        SQLModel.metadata.create_all(self.db)
        self.session_patch = patch.object(main, "get_session", lambda: Session(self.db))
        self.session_patch.start()
        main._platform_work_sync_jobs.clear()
        main._platform_work_sync_tasks.clear()

    async def asyncTearDown(self):
        tasks = list(main._platform_work_sync_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        main._platform_work_sync_jobs.clear()
        main._platform_work_sync_tasks.clear()
        self.session_patch.stop()
        self.db.dispose()

    def account(self, platform="xhs", **kwargs):
        with Session(self.db) as session:
            account = DouyinAccount(platform=platform, nickname="离线账号", status="active",
                                    sec_uid="fixture", **kwargs)
            session.add(account)
            session.commit()
            session.refresh(account)
            return account.id

    async def finish(self, platform):
        task = main._platform_work_sync_tasks.get(platform)
        if task:
            await task
        return await main.get_platform_work_sync(platform)

    async def test_multi_account_failure_isolation_and_deferred(self):
        ids = [self.account() for _ in range(5)]
        called = []

        async def sync(account_id):
            called.append(account_id)
            if account_id == ids[0]:
                raise HTTPException(400, "离线失败")
            if account_id == ids[1]:
                return {"ok": True, "skipped": True, "reason": "冷却", "source": "deferred"}
            if account_id == ids[2]:
                raise RuntimeError("离线异常")
            if account_id == ids[3]:
                return {"ok": True, "skipped": True, "reason": "跳过"}
            return {"ok": True, "fetched": 2, "added": 1}

        with patch.object(main, "sync_account_works", side_effect=sync):
            await main.start_platform_work_sync("xhs")
            job = await self.finish("xhs")
        self.assertEqual(called, ids)
        self.assertEqual(job["status"], "completed")
        self.assertEqual((job["processed"], job["succeeded"], job["failed"], job["deferred"]),
                         (5, 1, 2, 2))
        self.assertEqual([row["status"] for row in job["results"]],
                         ["failed", "deferred", "failed", "deferred", "completed"])

    async def test_same_platform_reuses_job_and_other_platform_isolated(self):
        xhs = self.account()
        douyin = self.account("douyin")
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def sync(account_id):
            calls.append(account_id)
            entered.set()
            await release.wait()
            return {"ok": True, "fetched": 0, "added": 0}

        with patch.object(main, "sync_account_works", side_effect=sync):
            first = await main.start_platform_work_sync("xhs")
            await entered.wait()
            second = await main.start_platform_work_sync("xhs")
            other = await main.start_platform_work_sync("douyin")
            self.assertEqual(first["id"], second["id"])
            self.assertNotEqual(first["id"], other["id"])
            self.assertEqual([r["account_id"] for r in other["results"]], [douyin])
            release.set()
            await self.finish("xhs")
            await self.finish("douyin")
        self.assertEqual(sorted(calls), sorted([xhs, douyin]))

    async def test_empty_and_unsupported_platform(self):
        self.assertEqual((await main.get_platform_work_sync("xhs"))["status"], "idle")
        with patch.object(main, "sync_account_works", new_callable=AsyncMock) as sync:
            await main.start_platform_work_sync("xhs")
            job = await self.finish("xhs")
            sync.assert_not_awaited()
        self.assertEqual((job["total"], job["processed"], job["succeeded"]), (0, 0, 0))
        self.assertEqual(job["status"], "completed")
        with self.assertRaises(HTTPException):
            await main.start_platform_work_sync("unsupported")

    async def test_real_single_sync_guard_and_upsert_reused_without_deletion(self):
        account_id = self.account()
        with Session(self.db) as session:
            session.add(AccountWork(platform="xhs", account_id=account_id,
                                    item_id="old", desc="保留旧作品"))
            session.add(AccountWork(platform="xhs", account_id=account_id,
                                    item_id="existing", desc="旧描述"))
            session.commit()
        identity = SimpleNamespace(ua="offline")
        engine = SimpleNamespace(_proxy_bad=lambda account: False)
        async def guard(*args, **kwargs):
            return await args[3]()

        engine.guarded_read_pair = AsyncMock(side_effect=guard)
        browser = SimpleNamespace(identity_for=lambda account: identity)
        items = [{"item_id": "existing", "desc": "更新描述"},
                 {"item_id": "new", "desc": "新增作品"}]
        with patch.object(main, "engine", engine), patch.object(main, "browser", browser), \
                patch.object(main, "fetch_account_works", AsyncMock(return_value=(items, ""))), \
                patch.object(main, "douyin_client_environment", return_value={}):
            await main.start_platform_work_sync("xhs")
            job = await self.finish("xhs")
        self.assertEqual(engine.guarded_read_pair.await_count, 1)
        self.assertEqual(job["results"][0]["added"], 1)
        with Session(self.db) as session:
            works = {work.item_id: work.desc for work in session.exec(select(AccountWork)).all()}
        self.assertEqual(works, {"old": "保留旧作品", "existing": "更新描述", "new": "新增作品"})

    async def test_each_supported_platform_only_reads_its_accounts(self):
        ids = {platform: self.account(platform) for platform in main._WORK_SYNC_PLATFORMS}
        with patch.object(main, "sync_account_works", new_callable=AsyncMock,
                          return_value={"ok": True, "fetched": 0, "added": 0}) as sync:
            for platform, account_id in ids.items():
                await main.start_platform_work_sync(platform)
                job = await self.finish(platform)
                self.assertEqual([r["account_id"] for r in job["results"]], [account_id])
                self.assertEqual(job["succeeded"], 1)
        self.assertEqual(sync.await_count, len(ids))

    async def test_real_guard_deferred_is_not_success(self):
        self.account()
        engine = SimpleNamespace(_proxy_bad=lambda account: False,
                                 guarded_read_pair=AsyncMock(return_value=([], "risk_deferred:冷却")))
        browser = SimpleNamespace(identity_for=lambda account: SimpleNamespace(ua="offline"))
        with patch.object(main, "engine", engine), patch.object(main, "browser", browser), \
                patch.object(main, "fetch_account_works", new_callable=AsyncMock) as fetch, \
                patch.object(main, "douyin_client_environment", return_value={}):
            await main.start_platform_work_sync("xhs")
            job = await self.finish("xhs")
            fetch.assert_not_awaited()
        self.assertEqual((job["succeeded"], job["deferred"]), (0, 1))
        self.assertEqual(job["results"][0]["reason"], "风控暂缓或已跳过，请检查账号状态")

    async def test_deleted_and_changed_platform_accounts_fail_without_sync(self):
        ids = [self.account() for _ in range(4)]
        calls = []

        async def sync(account_id):
            calls.append(account_id)
            if account_id == ids[0]:
                with Session(self.db) as session:
                    session.delete(session.get(DouyinAccount, ids[1]))
                    changed = session.get(DouyinAccount, ids[2])
                    changed.platform = "douyin"
                    session.add(changed)
                    session.commit()
            return {"ok": True, "fetched": 1, "added": 0}

        with patch.object(main, "sync_account_works", side_effect=sync):
            await main.start_platform_work_sync("xhs")
            job = await self.finish("xhs")
        self.assertEqual(calls, [ids[0], ids[3]])
        self.assertEqual((job["succeeded"], job["failed"]), (2, 2))
        self.assertEqual(job["results"][1]["error"], "账号已删除")
        self.assertEqual(job["results"][2]["error"], "账号已变更平台")

    async def test_error_and_result_secrets_never_exposed(self):
        ids = [self.account() for _ in range(5)]
        secret = "cookie=secret;token=secret"

        async def sync(account_id):
            if account_id == ids[0]:
                raise HTTPException(400, secret)
            if account_id == ids[1]:
                raise RuntimeError(secret)
            if account_id == ids[2]:
                return {"ok": True, "fetched": 1, "added": 0, "source": secret,
                        "message": secret, "token": secret, "cookie": secret}
            if account_id == ids[3]:
                return {"ok": True, "skipped": True, "reason": secret}
            return {"ok": False, "error": secret}

        with patch.object(main, "sync_account_works", side_effect=sync):
            await main.start_platform_work_sync("xhs")
            job = await self.finish("xhs")
        self.assertNotIn(secret, str(job))
        self.assertNotIn("token", job["results"][2])
        self.assertNotIn("cookie", job["results"][2])
        self.assertEqual((job["succeeded"], job["failed"], job["deferred"]), (1, 3, 1))

    async def test_unknown_platform_explicit_unsupported_without_fallback(self):
        with patch.object(main, "sync_account_works", new_callable=AsyncMock) as sync:
            for endpoint in (main.start_platform_work_sync, main.get_platform_work_sync):
                with self.assertRaises(HTTPException) as context:
                    await endpoint("unsupported")
                self.assertEqual(context.exception.status_code, 400)
                self.assertEqual(context.exception.detail["reason"], "unsupported_platform")
            sync.assert_not_awaited()
        self.assertEqual(main._platform_work_sync_jobs, {})

    async def test_ui_enables_bilibili_entry_and_explains_restart(self):
        from pathlib import Path
        source = (Path(main.__file__).parent / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("btn.disabled = !supported || active", source)
        self.assertIn('btn.hidden = false', source)
        self.assertNotIn("B站尚未接入作品同步", source)
        self.assertIn("B站仅同步空间公开视频，最多5页（150条）", source)
        self.assertIn("服务重启后丢失，无法跨重启恢复", source)

    async def test_routes_do_not_match_account_dynamic_routes(self):
        from starlette.routing import Match
        for method in ("GET", "POST"):
            scope = {"type": "http", "path": "/api/platform-work-sync/xhs", "method": method}
            routes = [route for route in main.app.routes if route.matches(scope)[0] == Match.FULL]
            self.assertEqual(len(routes), 1)
            self.assertEqual(routes[0].path, "/api/platform-work-sync/{platform}")


if __name__ == "__main__":
    unittest.main()
