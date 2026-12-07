import asyncio
from unittest.mock import AsyncMock

import pytest

import app.db as db
from app.browser import account_hub
from app.models import DouyinAccount
from app.platforms.bilibili.api import BiliApiError, BiliClient
from test_account_auth_health import health, probe, status
from test_project_optimizations import local_project


@pytest.mark.parametrize("platform", ["bilibili", "unknown", "shipinhao", "tiktok"])
def test_unsupported_social_reads_and_dm_stop_before_browser(platform):
    async def check():
        follows = await account_hub.fetch_follows(None, None, platform, "123", "following", set())
        conversations = await account_hub.fetch_dm_conversations(None, None, platform)
        sent = await account_hub.send_dm(None, None, platform, "123", text="测试")
        assert follows[0] == [] and follows[1].startswith("unsupported:")
        assert conversations[0] == [] and conversations[1].startswith("unsupported:")
        assert sent[0] is False and sent[1].startswith("unsupported:")
    asyncio.run(check())


@pytest.mark.parametrize("nav,error,expected", [
    ({}, None, "active"),
    ({"isLogin": True, "mid": 999, "uname": "错误身份"}, None, "active"),
    ({"isLogin": False}, None, "invalid"),
    ({"isLogin": True, "mid": 123, "uname": "本人"}, None, "active"),
    (None, BiliApiError("安全错误", status_code=412), "active"),
    (None, BiliApiError("安全错误", status_code=401), "invalid"),
])
def test_bilibili_health_strict_identity_and_auth_evidence(health, monkeypatch, nav, error, expected):
    with db.get_session() as session:
        account = session.get(DouyinAccount, health.account_id)
        account.platform = "bilibili"
        account.uid = account.sec_uid = "123"
        account.nickname = "原账号"
        account.cookie = "SESSDATA=secret; DedeUserID=123"
        session.add(account)
        session.commit()
    monkeypatch.setattr(BiliClient, "nav_info", AsyncMock(return_value=nav, side_effect=error))
    result = asyncio.run(health.engine._probe_account_health(probe(health)))
    assert status(health.account_id) == expected
    with db.get_session() as session:
        account = session.get(DouyinAccount, health.account_id)
        assert account.uid == account.sec_uid == "123"
        if nav != {"isLogin": True, "mid": 123, "uname": "本人"}:
            assert account.nickname == "原账号"
    if nav == {} or (nav and nav.get("mid") == 999):
        assert not result["ok"]
