"""原账号TV授权绑定、CAS与凭据脱敏离线测试。"""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models import DouyinAccount
from app.platforms.bilibili import qrlogin, tv_login


def credentials(mid=123):
    return {"platform": "BiliTV", "sso": [], "cookie_info": {"cookies": [
        {"name": "SESSDATA", "value": "fake-session"},
        {"name": "bili_jct", "value": "fake-csrf"},
        {"name": "DedeUserID", "value": str(mid)},
    ]}, "token_info": {"mid": mid, "access_token": "fake-access",
                          "refresh_token": "fake-refresh", "expires_in": 3600}}


@pytest.fixture
def setup(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(DouyinAccount(id=13, platform="bilibili", uid="123", nickname="保留昵称",
                                  cookie="old-cookie", storage_state="old-storage", profile_dir="保留画像"))
        session.commit()
    service = tv_login.TVLoginService(lambda: Session(engine))
    monkeypatch.setattr(qrlogin, "start_tv_qr", AsyncMock(return_value={
        "auth_code": "fake-auth", "image": "data:image/png;base64,fake", "expires_in": 180,
        "url": "https://passport.bilibili.com/tv/login?auth_code=fake-auth"}))
    monkeypatch.setattr(qrlogin, "poll_tv_qr", AsyncMock(return_value={
        "state": "confirmed", "credentials": credentials()}))
    yield service, engine
    engine.dispose()


def test_success_only_updates_original_credentials(setup):
    service, engine = setup
    qr = asyncio.run(service.start(13))
    assert "auth_code" not in qr
    result = asyncio.run(service.poll(13, qr["task_id"]))
    assert result["status"] == "confirmed" and result["account_id"] == 13
    assert "fake-access" not in json.dumps(result) and "fake-refresh" not in json.dumps(result)
    with Session(engine) as session:
        accounts = session.exec(select(DouyinAccount)).all()
        assert len(accounts) == 1
        account = accounts[0]
        assert json.loads(account.cookie) == credentials()
        assert json.loads(account.storage_state)["cookies"][-1]["value"] == "123"
        assert account.nickname == "保留昵称" and account.profile_dir == "保留画像"
    assert asyncio.run(service.poll(13, qr["task_id"]))["status"] == "expired"


def test_bound_account_cannot_be_replaced(setup):
    service, _ = setup
    qr = asyncio.run(service.start(13))
    assert asyncio.run(service.poll(14, qr["task_id"]))["status"] == "expired"
    qrlogin.poll_tv_qr.assert_not_awaited()
    assert asyncio.run(service.poll(13, qr["task_id"]))["status"] == "confirmed"


@pytest.mark.parametrize("field,value", [("cookie", "concurrent-cookie"), ("storage_state", "concurrent-state"),
                                         ("uid", "456"), ("proxy", "http://changed.invalid")])
def test_cas_rejects_concurrent_account_changes(setup, field, value):
    service, engine = setup
    qr = asyncio.run(service.start(13))
    with Session(engine) as session:
        account = session.get(DouyinAccount, 13)
        setattr(account, field, value)
        session.add(account)
        session.commit()
    with pytest.raises(qrlogin.BilibiliLoginError, match="已变更或删除"):
        asyncio.run(service.poll(13, qr["task_id"]))
    with Session(engine) as session:
        account = session.get(DouyinAccount, 13)
        assert getattr(account, field) == value
        assert "fake-access" not in account.cookie


def test_mismatched_scan_never_writes(setup, monkeypatch):
    service, engine = setup
    qr = asyncio.run(service.start(13))
    monkeypatch.setattr(qrlogin, "poll_tv_qr", AsyncMock(return_value={
        "state": "confirmed", "credentials": credentials(456)}))
    with pytest.raises(qrlogin.BilibiliLoginError, match="原账号不匹配"):
        asyncio.run(service.poll(13, qr["task_id"]))
    with Session(engine) as session:
        assert session.get(DouyinAccount, 13).cookie == "old-cookie"
    assert qr["task_id"] not in service.tasks


def test_expired_task_does_not_poll(setup):
    service, _ = setup
    qr = asyncio.run(service.start(13))
    service.tasks[qr["task_id"]].expires_at = 0
    assert asyncio.run(service.poll(13, qr["task_id"]))["status"] == "expired"
    qrlogin.poll_tv_qr.assert_not_awaited()


def test_deleted_account_never_recreated(setup):
    service, engine = setup
    qr = asyncio.run(service.start(13))
    with Session(engine) as session:
        session.delete(session.get(DouyinAccount, 13))
        session.commit()
    with pytest.raises(qrlogin.BilibiliLoginError, match="已变更或删除"):
        asyncio.run(service.poll(13, qr["task_id"]))
    with Session(engine) as session:
        assert session.get(DouyinAccount, 13) is None


def test_parallel_confirmations_write_once(setup):
    service, _ = setup

    async def run():
        qr = await service.start(13)
        return await asyncio.gather(service.poll(13, qr["task_id"]), service.poll(13, qr["task_id"]))

    results = asyncio.run(run())
    assert sorted(row["status"] for row in results) == ["confirmed", "expired"]
    assert qrlogin.poll_tv_qr.await_count == 1


@pytest.mark.parametrize("uid", ["", "not-uid", "0"])
def test_invalid_original_uid_rejected_before_network(setup, uid):
    service, engine = setup
    with Session(engine) as session:
        account = session.get(DouyinAccount, 13)
        account.uid = uid
        session.add(account)
        session.commit()
    with pytest.raises(qrlogin.BilibiliLoginError, match="有效UID"):
        asyncio.run(service.start(13))
    qrlogin.start_tv_qr.assert_not_awaited()


def test_account_bound_http_endpoints(setup, monkeypatch):
    service, _ = setup
    monkeypatch.setattr(tv_login, "service", service)
    app = FastAPI()
    app.include_router(tv_login.router)
    with TestClient(app) as client:
        qr_response = client.post("/api/accounts/13/bilibili/tv-qr/start")
        assert qr_response.status_code == 200
        qr = qr_response.json()
        assert "auth_code" not in qr
        wrong = client.get("/api/accounts/14/bilibili/tv-qr/poll", params={"task_id": qr["task_id"]})
        assert wrong.json()["status"] == "expired"
        result = client.get("/api/accounts/13/bilibili/tv-qr/poll", params={"task_id": qr["task_id"]})
        assert result.status_code == 200 and result.json()["status"] == "confirmed"
        assert "fake-access" not in result.text and "fake-refresh" not in result.text
        assert client.post("/api/accounts/999/bilibili/tv-qr/start").status_code == 400
