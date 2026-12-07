"""B站TV原生扫码凭据离线回归；只使用虚构凭据与模拟网络。"""
import asyncio
import hashlib
import json
import subprocess
from copy import deepcopy
from urllib.parse import parse_qs, urlencode
from unittest.mock import AsyncMock

import httpx
import pytest

from app.platforms.bilibili import publish, qrlogin


COOKIES = {"SESSDATA": "fake-session", "bili_jct": "fake-csrf", "DedeUserID": "123"}


def oauth_payload():
    return {
        "cookie_info": {"cookies": [{"name": k, "value": v} for k, v in COOKIES.items()]},
        "sso": [], "platform": "BiliTV",
        "token_info": {"access_token": "fake-access", "refresh_token": "fake-refresh",
                       "mid": 123, "expires_in": 3600},
    }


def test_web_refresh_token_is_not_oauth():
    data = json.loads(qrlogin.build_biliup_cookie(COOKIES, mid="123", refresh_token="web-refresh"))
    assert data["platform"] == "Web"
    assert data["web_refresh_token"] == "web-refresh"
    assert "token_info" not in data
    assert qrlogin.cookies_dict(json.dumps(data)) == COOKIES


def test_tv_form_signs_sorted_fields(monkeypatch):
    monkeypatch.setattr(qrlogin.time, "time", lambda: 123)
    form = qrlogin._tv_form(auth_code="fake-code")
    signature = form.pop("sign")
    assert signature == hashlib.md5((urlencode(sorted(form.items())) + qrlogin._TV_APPSEC).encode()).hexdigest()


def install_transport(monkeypatch, responses):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=responses[len(calls) - 1])

    monkeypatch.setattr(qrlogin, "_client", lambda **kw: httpx.AsyncClient(
        headers=qrlogin._headers(), transport=httpx.MockTransport(handle)))
    return calls


@pytest.mark.parametrize("legacy", [False, True])
def test_web_and_legacy_require_explicit_scan_without_network(monkeypatch, legacy):
    payload = json.loads(qrlogin.build_biliup_cookie(COOKIES))
    if legacy:
        payload.update(platform="BiliTV", token_info={
            "access_token": "web-refresh", "refresh_token": "web-refresh", "mid": 123, "expires_in": 3600})
    before = deepcopy(payload)
    monkeypatch.setattr(qrlogin, "_client", lambda **kw: pytest.fail("不应自动确认或请求授权"))
    with pytest.raises(qrlogin.BilibiliLoginError, match="原生 OAuth 扫码"):
        asyncio.run(qrlogin.ensure_biliup_credentials(payload))
    assert payload == before


def test_tv_authorization_matches_native_scan_contract(monkeypatch):
    url = "https://passport.bilibili.com/tv/login?auth_code=fake-code"
    calls = install_transport(monkeypatch, [
        {"code": 0, "data": {"auth_code": "fake-code", "url": url}},
        {"code": 86039}, {"code": 0, "data": oauth_payload()},
    ])
    qr = asyncio.run(qrlogin.start_tv_qr())
    assert qr["url"] == url and qr["image"].startswith("data:image/png;base64,")
    assert qr["expires_in"] == 180
    assert asyncio.run(qrlogin.poll_tv_qr(qr["auth_code"]))["state"] == "waiting"
    assert asyncio.run(qrlogin.poll_tv_qr(qr["auth_code"]))["credentials"] == oauth_payload()
    assert [request.url.path for request in calls] == [
        "/x/passport-tv-login/qrcode/auth_code", "/x/passport-tv-login/qrcode/poll",
        "/x/passport-tv-login/qrcode/poll"]
    for request in calls:
        assert request.method == "POST" and "cookie" not in request.headers
        assert "origin" not in request.headers and request.headers["accept"] == "*/*"
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        signature = form.pop("sign")
        assert signature == hashlib.md5((urlencode(sorted(form.items())) + qrlogin._TV_APPSEC).encode()).hexdigest()


def test_native_oauth_is_preserved(monkeypatch):
    monkeypatch.setattr(qrlogin, "_client", lambda **kw: pytest.fail("不应发起网络请求"))
    payload = oauth_payload()
    assert asyncio.run(qrlogin.ensure_biliup_credentials(payload)) is payload


@pytest.mark.parametrize("invalid_field", [
    "same_tokens", "zero_lifetime", "negative_lifetime", "missing_session", "missing_csrf",
    "missing_mid", "different_cookie_mid", "different_token_mid",
])
def test_poll_rejects_inconsistent_credentials(monkeypatch, invalid_field):
    data = oauth_payload()
    if invalid_field == "same_tokens":
        data["token_info"]["refresh_token"] = data["token_info"]["access_token"]
    elif invalid_field in ("zero_lifetime", "negative_lifetime"):
        data["token_info"]["expires_in"] = 0 if invalid_field == "zero_lifetime" else -1
    elif invalid_field == "different_cookie_mid":
        data["cookie_info"]["cookies"][-1]["value"] = "456"
    elif invalid_field == "different_token_mid":
        data["token_info"]["mid"] = 456
    else:
        missing = {"missing_session": "SESSDATA", "missing_csrf": "bili_jct", "missing_mid": "DedeUserID"}[invalid_field]
        data["cookie_info"]["cookies"] = [row for row in data["cookie_info"]["cookies"] if row["name"] != missing]
    install_transport(monkeypatch, [{"code": 0, "data": data}])
    with pytest.raises(qrlogin.BilibiliLoginError):
        asyncio.run(qrlogin.poll_tv_qr("fake-code"))


@pytest.mark.parametrize("url", ["https://untrusted.invalid/qr", "http://passport.bilibili.com/qr",
                                 "https://passport.bilibili.com@untrusted.invalid/qr",
                                 "https://passport.bilibili.com:invalid/qr"])
def test_rejects_unofficial_qr_url(monkeypatch, url):
    install_transport(monkeypatch, [{"code": 0, "data": {"auth_code": "fake-code", "url": url}}])
    with pytest.raises(qrlogin.BilibiliLoginError, match="官方HTTPS"):
        asyncio.run(qrlogin.start_tv_qr())


@pytest.mark.parametrize("code,state", [(86039, "waiting"), (86090, "scanned"), (86038, "expired"), (86040, "expired")])
def test_tv_states(monkeypatch, code, state):
    install_transport(monkeypatch, [{"code": code, "message": "fake-sensitive"}])
    assert asyncio.run(qrlogin.poll_tv_qr("fake-code"))["state"] == state


def test_rejects_conflicting_duplicate_identity_cookie():
    data = oauth_payload()
    data["cookie_info"]["cookies"].insert(0, {"name": "DedeUserID", "value": "456"})
    with pytest.raises(qrlogin.BilibiliLoginError, match="账号不匹配"):
        asyncio.run(qrlogin.ensure_biliup_credentials(data))


def test_network_exception_does_not_disclose_secrets(monkeypatch):
    def fail(**kw):
        raise RuntimeError("fake-sensitive-access-token")
    monkeypatch.setattr(qrlogin, "_client", fail)
    with pytest.raises(qrlogin.BilibiliLoginError) as exc:
        asyncio.run(qrlogin.start_tv_qr())
    assert "fake-sensitive" not in str(exc.value)


def test_tv_does_not_follow_redirects(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(307, headers={"location": "https://untrusted.invalid/login"})

    monkeypatch.setattr(qrlogin, "_client", lambda **kw: httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True))
    with pytest.raises(qrlogin.BilibiliLoginError, match="请求失败"):
        asyncio.run(qrlogin.start_tv_qr())
    assert len(calls) == 1 and calls[0].url.host == "passport.bilibili.com"


def test_web_authorization_never_launches_upload(monkeypatch, tmp_path):
    video = tmp_path / "test.mp4"
    video.write_bytes(b"fake-video")
    monkeypatch.setattr(qrlogin, "_client", lambda **kw: pytest.fail("不应自动授权"))
    monkeypatch.setattr(publish, "run_biliup_command", lambda args: pytest.fail("禁止投稿"))
    result = asyncio.run(publish.publish_bilibili(
        qrlogin.build_biliup_cookie(COOKIES), "测试", "", [str(video)], ai_declaration="ai_best_effort"))
    assert result[0] is False and result[1] == "" and "原生 OAuth 扫码" in result[2]


def test_ai_declaration_failure_never_retries_without_declaration(monkeypatch, tmp_path):
    video = tmp_path / "test.mp4"
    video.write_bytes(b"fake-video")
    calls = []

    def run(args):
        calls.append(args)
        with open(args[1], encoding="utf-8") as stream:
            assert json.load(stream)["token_info"]["access_token"] == "fake-access"
        return subprocess.CompletedProcess(args, 2, "", "unexpected argument --extra-fields")

    monkeypatch.setattr(publish, "run_biliup_command", run)
    result = asyncio.run(publish.publish_bilibili(
        json.dumps(oauth_payload()), "测试", "测试", [str(video)], ai_declaration="ai_generated"))
    assert result[0] is False and "未去掉声明重试" in result[2]
    assert len(calls) == 1 and "--submit" in calls[0] and "web" in calls[0]
    declaration = calls[0][calls[0].index("--extra-fields") + 1]
    assert json.loads(declaration) == {"creation_statement": {"id": 1}}


@pytest.mark.parametrize("returncode", [0, 2])
def test_best_effort_does_not_send_unverified_declaration_id(monkeypatch, tmp_path, returncode):
    video = tmp_path / "test.mp4"
    video.write_bytes(b"fake-video")
    calls = []

    def run(args):
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, "", "模拟失败" if returncode else "")

    monkeypatch.setattr(publish, "run_biliup_command", run)
    monkeypatch.setattr(publish, "ensure_biliup_credentials", AsyncMock(return_value=oauth_payload()))
    result = asyncio.run(publish.publish_bilibili(
        json.dumps(oauth_payload()), "测试", "正文", [str(video)], ai_declaration="ai_best_effort"))
    assert len(calls) == 1 and "--extra-fields" not in calls[0] and "--submit" not in calls[0]
    assert not any("creation_statement" in arg for arg in calls[0])
    if returncode == 0:
        assert result[0] is True and "原生 AI 声明未添加" in result[2]
    else:
        assert result[0] is False and result[2] == "模拟失败"


def test_authorization_failure_does_not_launch_cli(monkeypatch, tmp_path):
    video = tmp_path / "test.mp4"
    video.write_bytes(b"fake-video")
    monkeypatch.setattr(publish, "run_biliup_command", lambda args: pytest.fail("不应执行CLI"))
    result = asyncio.run(publish.publish_bilibili('{"cookies": []}', "测试", "", [str(video)]))
    assert result[0] is False and "重新扫码" in result[2]
