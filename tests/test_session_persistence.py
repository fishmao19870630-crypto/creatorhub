"""运行期会话落库测试：仅内存 SQLite，不启动浏览器或访问运行数据库。"""
import asyncio
import copy
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.browser.identity import Identity
from app.browser.manager import BrowserManager
from app.browser import session_persistence as persistence
from app.models import DouyinAccount


def state(name="web_session", value="fresh", domain=".xiaohongshu.com"):
    return {"cookies": [{"name": name, "value": value, "domain": domain,
                         "path": "/", "expires": -1}], "origins": []}


@pytest.fixture
def account(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)

    @contextmanager
    def isolated_session():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(persistence, "get_session", isolated_session)
    with isolated_session() as session:
        row = DouyinAccount(platform="xhs", sec_uid="self-id",
                            profile_dir=str(tmp_path / "profile"),
                            storage_state=json.dumps(state(value="old")),
                            creator_storage_state="")
        session.add(row)
        session.commit()
        session.refresh(row)
        identity = Identity.from_account(row, str(tmp_path), "")
    yield identity, isolated_session
    engine.dispose()


def save(identity, baseline, **kwargs):
    return persistence.persist_authenticated_state(
        identity, baseline, scope=kwargs.pop("scope", "web"),
        authenticated_user_id=kwargs.pop("user_id", "self-id"),
        state=kwargs.pop("state", state()), **kwargs)


def test_refresh_is_atomic_scoped_and_preserves_session_expiry(account):
    identity, sessions = account
    baseline = persistence.session_baseline(identity)
    assert save(identity, baseline)
    assert save(identity, baseline, state=state(value="rotated"))
    with sessions() as session:
        row = session.get(DouyinAccount, identity.account_id)
        assert json.loads(row.storage_state)["cookies"][0]["value"] == "rotated"
        assert json.loads(row.storage_state)["cookies"][0]["expires"] == -1
        assert row.creator_storage_state == ""


@pytest.mark.parametrize("change", ["storage_state", "creator_storage_state", "profile_dir", "sec_uid"])
def test_new_login_or_identity_change_rejects_old_context(account, change):
    identity, sessions = account
    baseline = persistence.session_baseline(identity)
    with sessions() as session:
        row = session.get(DouyinAccount, identity.account_id)
        setattr(row, change, "new-login")
        session.add(row)
        session.commit()
    assert not save(identity, baseline)
    with sessions() as session:
        assert getattr(session.get(DouyinAccount, identity.account_id), change) == "new-login"


@pytest.mark.parametrize("user_id", ["", "other-id"])
def test_missing_or_different_self_identity_never_saves(account, user_id):
    identity, _ = account
    assert not save(identity, persistence.session_baseline(identity), user_id=user_id)


def test_scope_validation_rejects_guests_empty_other_platform_and_expired(account):
    identity, _ = account
    baseline = persistence.session_baseline(identity)
    for invalid in ({}, {"cookies": None}, {"cookies": [], "origins": None},
                    state(value=""), state(name="a1"),
                    state(domain=".notxiaohongshu.com"),
                    state(domain=".xiaohongshu.com.attacker.test")):
        assert not save(identity, baseline, state=invalid)
    expired = state()
    expired["cookies"][0]["expires"] = 1
    assert not save(identity, baseline, state=expired)
    assert not save(identity, baseline, scope="creator")
    identity.platform = "kuaishou"
    assert not save(identity, baseline)


def test_xhs_creator_does_not_overwrite_web_or_leak_creator_into_web(account):
    identity, sessions = account
    baseline = persistence.session_baseline(identity)
    creator = state(name="galaxy_creator_session_id", domain="creator.xiaohongshu.com")
    original_web = identity.session_snapshots["web"]
    assert save(identity, baseline, scope="creator", state=creator)
    with sessions() as session:
        row = session.get(DouyinAccount, identity.account_id)
        assert row.storage_state == original_web
        assert json.loads(row.creator_storage_state)["cookies"][0]["name"] == "galaxy_creator_session_id"
    combined = state()
    combined["cookies"] += creator["cookies"]
    combined["origins"] = [{"origin": "https://creator.xiaohongshu.com", "localStorage": []}]
    web = json.loads(persistence.scoped_state(combined, "xhs", "web"))
    assert len(web["cookies"]) == 1
    assert web["origins"] == []


def test_creator_scope_rejects_client_id_and_excludes_web_state():
    weak = state("customerClientId", domain="creator.xiaohongshu.com")
    assert not persistence.scoped_state(weak, "xhs", "creator")
    mixed = state("galaxy_creator_session_id")
    mixed["cookies"] += state()["cookies"]
    mixed["cookies"] += state("a1")["cookies"]
    mixed["origins"] = [{"origin": "https://www.xiaohongshu.com", "localStorage": []},
                        {"origin": "https://creator.xiaohongshu.com", "localStorage": []}]
    creator = json.loads(persistence.scoped_state(mixed, "xhs", "creator"))
    assert [cookie["name"] for cookie in creator["cookies"]] == ["galaxy_creator_session_id"]
    assert [origin["origin"] for origin in creator["origins"]] == ["https://creator.xiaohongshu.com"]


def test_channels_authenticated_state_synchronizes_both_columns_repeatedly(account):
    identity, sessions = account
    with sessions() as session:
        row = session.get(DouyinAccount, identity.account_id)
        row.platform = "shipinhao"
        row.creator_storage_state = json.dumps(state("_finder_auth", "new-qr", ".weixin.qq.com"))
        session.add(row)
        session.commit()
        session.refresh(row)
        identity = Identity.from_account(row, identity.profile_dir, "")
    from app.browser.manager import _bridge_cookies
    assert _bridge_cookies(identity.bridge_states)[-1]["value"] == "new-qr"
    baseline = persistence.session_baseline(identity)
    for token in ("fresh", "rotated"):
        assert save(identity, baseline, state=state("_finder_auth", token, ".weixin.qq.com"))
        with sessions() as session:
            row = session.get(DouyinAccount, identity.account_id)
            assert row.storage_state == row.creator_storage_state
            assert json.loads(row.storage_state)["cookies"][0]["value"] == token


def test_old_context_cannot_adopt_new_database_baseline(account):
    identity, sessions = account
    old_baseline = persistence.session_baseline(identity)
    with sessions() as session:
        row = session.get(DouyinAccount, identity.account_id)
        row.storage_state = json.dumps(state(value="new-qr-login"))
        session.add(row)
        session.commit()
        session.refresh(row)
        fresh_identity = Identity.from_account(row, identity.profile_dir, "")
    assert not save(fresh_identity, old_baseline, state=state(value="old-context"))


def test_channels_requires_strong_cookie_and_never_saves_creator():
    assert persistence.scoped_state(state("wxuin", domain=".weixin.qq.com"), "shipinhao", "web") == ""
    assert persistence.scoped_state(state("_finder_auth", domain=".weixin.qq.com"), "shipinhao", "web")
    assert persistence.scoped_state(state("_finder_auth", domain=".weixin.qq.com"), "shipinhao", "creator") == ""


@pytest.mark.parametrize("platform", ["xhs", "shipinhao"])
def test_forced_bridge_protects_fixed_profile_and_does_not_reset_baseline(account, platform):
    identity, _ = account
    identity.platform = platform
    name, domain = (("web_session", ".xiaohongshu.com") if platform == "xhs"
                    else ("_finder_auth", ".weixin.qq.com"))
    identity.bridge_states = (json.dumps(state(name, "older-db", domain)),)
    ctx = SimpleNamespace(cookies=AsyncMock(return_value=state(name, "profile", domain)["cookies"]),
                          add_cookies=AsyncMock())
    asyncio.run(BrowserManager._bridge_identity_cookies(ctx, identity, overwrite=True))
    fixed_baseline = copy.deepcopy(ctx._creatorhub_session_baseline)
    identity.session_snapshots["web"] = "new-login"
    asyncio.run(BrowserManager._bridge_identity_cookies(ctx, identity, overwrite=True))
    assert ctx._creatorhub_session_baseline == fixed_baseline
    ctx.add_cookies.assert_not_awaited()


def test_manager_never_opens_browser_and_pins_context_baseline(account):
    identity, sessions = account
    baseline = persistence.session_baseline(identity)
    ctx = SimpleNamespace(storage_state=AsyncMock(return_value=state()),
                          _creatorhub_session_baseline=copy.deepcopy(baseline),
                          _creatorhub_session_save_lock=asyncio.Lock())
    browser = object.__new__(BrowserManager)
    browser._contexts = {identity.key: ctx}
    browser.context_for = AsyncMock(side_effect=AssertionError("不得启动浏览器"))
    assert asyncio.run(browser.save_authenticated_session(
        identity, scope="web", authenticated_user_id="self-id", context=ctx))
    stale_identity = copy.deepcopy(identity)
    stale_identity.session_snapshots = baseline["snapshots"]
    old_ctx = SimpleNamespace(storage_state=AsyncMock(return_value=state(value="stale")),
                              _creatorhub_session_baseline=baseline,
                              _creatorhub_session_save_lock=asyncio.Lock())
    assert not asyncio.run(browser.save_authenticated_session(
        stale_identity, scope="web", authenticated_user_id="self-id", context=old_ctx))
    old_ctx.storage_state.assert_not_awaited()
    browser.context_for.assert_not_awaited()
