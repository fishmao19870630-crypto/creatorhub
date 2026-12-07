"""视频号本人登录态探测的离线回归；所有页面与响应均为模拟对象。"""
import asyncio
import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.browser.channels_fetcher import (
    BASE,
    PLATFORM_URL,
    _channels_profile_route,
    fetch_channels_self_profile,
)
from app.risk import RiskCategory, classify_platform_error


AUTH_URL = BASE + "/cgi-bin/mmfinderassistant-bin/auth/get_auth_info"
PROFILE = {"errCode": 0, "data": {"finderUser": {
    "nickname": "测试本人", "username": "private-finder-id",
}}}


def response(payload=PROFILE, url=AUTH_URL, status=200, broken=False):
    return SimpleNamespace(url=url, status=status, json=AsyncMock(
        side_effect=RuntimeError("private-response-body") if broken else None,
        return_value=payload))


class Page:
    def __init__(self, *, responses=(), routes=(PLATFORM_URL,), late=(),
                 login_button=False, navigation_error=False, dom_error=False):
        self.url = PLATFORM_URL
        self.responses = responses
        self.routes = routes
        self.late = late
        self.login_button = login_button
        self.navigation_error = navigation_error
        self.dom_error = dom_error
        self.waits = []
        self.closed = False
        self.context = object()
        self.save_session = AsyncMock(return_value=True)

    def on(self, event, callback):
        assert event == "response"
        self.callback = callback

    async def goto(self, url, **_kwargs):
        assert url == PLATFORM_URL
        for item in self.responses:
            await self.callback(item)
        if self.navigation_error:
            raise TimeoutError("secret-cookie token https://private.test/?credential=private")

    async def wait_for_timeout(self, delay):
        self.waits.append(delay)
        index = len(self.waits) - 1
        self.url = self.routes[min(index, len(self.routes) - 1)]
        if index < len(self.late):
            for item in self.late[index]:
                await self.callback(item)

    def get_by_text(self, text, **_kwargs):
        assert text == "登录"
        if self.dom_error:
            raise RuntimeError("private-dom-error")
        return SimpleNamespace(first=SimpleNamespace(
            is_visible=AsyncMock(return_value=self.login_button)))

    async def close(self):
        self.closed = True


def probe(page, expected_user_id=""):
    manager = SimpleNamespace(new_page=AsyncMock(return_value=page),
                              save_authenticated_session=page.save_session)
    identity = SimpleNamespace(session_user_id=expected_user_id)
    output = io.StringIO()
    with redirect_stdout(output):
        result = asyncio.run(fetch_channels_self_profile(manager, identity))
    if result[0]:
        page.save_session.assert_awaited_once_with(
            identity, scope="web", authenticated_user_id="private-finder-id",
            context=page.context)
    else:
        page.save_session.assert_not_awaited()
    assert page.closed
    assert len(page.waits) <= 3
    return result, output.getvalue()


class ChannelsSelfProfileTests(unittest.TestCase):
    def test_authenticated_profile_wins_over_login_button_and_route(self):
        for route in (PLATFORM_URL, BASE + "/login.html?token=private"):
            page = Page(responses=[response()], routes=[route], login_button=True)
            (profile, error), _ = probe(page)
            self.assertEqual(profile["finderUser"]["nickname"], "测试本人")
            self.assertEqual(error, "")

    def test_authenticated_profile_wins_over_conflicting_error_in_either_order(self):
        denied = response({"errCode": 401, "message": "unauthorized"})
        for responses in ([response(), denied], [denied, response()]):
            (profile, error), _ = probe(Page(responses=responses))
            self.assertTrue(profile)
            self.assertEqual(error, "")

    def test_profile_survives_navigation_failure(self):
        (profile, error), _ = probe(Page(responses=[response()], navigation_error=True))
        self.assertTrue(profile)
        self.assertEqual(error, "")

    def test_delayed_authenticated_response_is_accepted(self):
        page = Page(routes=[BASE + "/login.html", PLATFORM_URL], late=[[], [response()]])
        (profile, error), _ = probe(page)
        self.assertTrue(profile)
        self.assertEqual(error, "")
        self.assertEqual(page.waits, [3500, 1000])

    def test_stable_real_login_route_is_logged_out(self):
        for path in ("/login", "/login.html", "/platform/login"):
            page = Page(routes=[BASE + path + "?redirect=/platform"], login_button=False)
            self.assertEqual(probe(page)[0], ({}, "logged_out"))
            self.assertEqual(page.waits, [3500, 1000, 1000])

    def test_transient_or_changed_login_route_is_indeterminate(self):
        for routes in ([BASE + "/login.html", PLATFORM_URL],
                       [PLATFORM_URL, BASE + "/login.html"],
                       [BASE + "/login", BASE + "/login.html"]):
            self.assertEqual(probe(Page(routes=routes))[0], ({}, "indeterminate"))

    def test_login_text_alone_is_not_auth_loss(self):
        self.assertEqual(probe(Page(login_button=True))[0], ({}, "no_profile_data"))

    def test_wrong_host_or_login_in_query_never_counts_as_login_route(self):
        for url in ("https://channels.weixin.qq.com.evil.test/login.html",
                    "https://evil.test/?next=" + BASE + "/login.html",
                    BASE + "/platform?redirect=/login.html",
                    BASE + "/platform/login-history", "about:blank"):
            error = probe(Page(routes=[url], login_button=True))[0][1]
            self.assertNotEqual(error, "logged_out")

    def test_explicit_business_unauthorized_is_logged_out(self):
        for payload in ({"errCode": 401},
                        {"errCode": -1, "errMsg": "未登录"},
                        {"baseResponse": {"retCode": -1, "errMsg": "login expired"}}):
            self.assertEqual(probe(Page(responses=[response(payload)]))[0],
                             ({}, "logged_out"))

    def test_unknown_errors_or_missing_success_cannot_authenticate_identity(self):
        for payload in ({"errCode": -1, "data": PROFILE["data"]},
                        {"data": PROFILE["data"]},
                        {"errCode": 0, "data": {}},
                        {"errCode": 0, "data": {"finderUser": {"nickname": "游客", "guest": True}}}):
            self.assertEqual(probe(Page(responses=[response(payload)]))[0],
                             ({}, "no_profile_data"))

    def test_base_response_success_and_finder_alias_are_supported(self):
        payload = {"baseResponse": {"retCode": "0"},
                   "data": {"finder": {"nickName": "测试本人", "finderUsername": "private-finder-id"}}}
        (profile, error), _ = probe(Page(responses=[response(payload)]))
        self.assertEqual(profile["finderUser"]["nickName"], "测试本人")
        self.assertEqual(error, "")

    def test_response_from_wrong_host_or_non_self_endpoint_is_ignored(self):
        for url in (AUTH_URL.replace("channels.weixin.qq.com", "evil.test"),
                    AUTH_URL + "/other", BASE + "/other?next=" + AUTH_URL,
                    AUTH_URL.replace("get_auth_info", "other")):
            self.assertEqual(probe(Page(responses=[response(url=url)]))[0],
                             ({}, "no_profile_data"))

    def test_nickname_or_guest_id_alone_cannot_authenticate_or_save_session(self):
        for finder in ({"nickname": "测试本人"},
                       {"nickname": "游客", "uid": "0"},
                       {"nickname": "游客", "username": "private-finder-id", "guest": True}):
            self.assertEqual(probe(Page(responses=[response({
                "errCode": 0, "data": {"finderUser": finder},
            })]))[0], ({}, "no_profile_data"))

    def test_session_save_failure_does_not_discard_authenticated_profile(self):
        page = Page(responses=[response()])
        page.save_session.side_effect = RuntimeError("private-token")
        (profile, error), log = probe(page)
        self.assertTrue(profile)
        self.assertEqual(error, "")
        self.assertNotIn("private-token", log)
        self.assertIn("session_saved=False", log)

    def test_authenticated_identity_must_match_original_account(self):
        page = Page(responses=[response()])
        (profile, error), log = probe(page, expected_user_id="original-private-id")
        self.assertEqual((profile, error), ({}, "identity_mismatch"))
        self.assertNotEqual(classify_platform_error(error)[0], RiskCategory.AUTH)
        self.assertNotIn("original-private-id", log)
        self.assertNotIn("private-finder-id", log)

    def test_matching_account_identity_can_return_profile_and_save(self):
        (profile, error), _ = probe(Page(responses=[response()]),
                                   expected_user_id="private-finder-id")
        self.assertTrue(profile)
        self.assertEqual(error, "")

    def test_conflicting_account_identity_is_rejected_in_either_response_order(self):
        wrong = response({"errCode": 0, "data": {"finderUser": {
            "nickname": "其他账号", "username": "other-private-id",
        }}})
        for responses in ([response(), wrong], [wrong, response()]):
            page = Page(responses=responses)
            self.assertEqual(probe(page, expected_user_id="private-finder-id")[0],
                             ({}, "identity_mismatch"))

    def test_non_success_http_cannot_authenticate_profile(self):
        self.assertEqual(probe(Page(responses=[response(status=500)]))[0],
                         ({}, "no_profile_data"))

    def test_loading_failures_are_indeterminate_and_not_auth(self):
        for page in (Page(navigation_error=True, routes=[BASE + "/login.html"]),
                     Page(responses=[response(broken=True)]),
                     Page(routes=["chrome-error://chromewebdata/"])):
            (_, error), _ = probe(page)
            self.assertEqual(error, "indeterminate")
            self.assertNotEqual(classify_platform_error(error)[0], RiskCategory.AUTH)

    def test_unreadable_dom_without_evidence_is_not_logged_out(self):
        self.assertEqual(probe(Page(dom_error=True))[0], ({}, "no_profile_data"))

    def test_page_creation_error_is_indeterminate_without_sensitive_diagnostic(self):
        manager = SimpleNamespace(new_page=AsyncMock(side_effect=RuntimeError("cookie=private")))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(asyncio.run(fetch_channels_self_profile(manager, SimpleNamespace())),
                             ({}, "indeterminate"))
        self.assertNotIn("private", output.getvalue())

    def test_diagnostics_never_include_url_payload_or_exception_details(self):
        page = Page(responses=[response(url=AUTH_URL + "?token=private-token")],
                    routes=[BASE + "/login.html?cookie=private-cookie"],
                    navigation_error=True)
        (_, error), log = probe(page)
        self.assertEqual(error, "")
        for secret in ("private", "测试本人", "cookie", "token", "https://", "?"):
            self.assertNotIn(secret, log)
        self.assertIn("outcome=authenticated", log)

    def test_route_parser_rejects_non_https_and_malformed_urls(self):
        for url in ("http://channels.weixin.qq.com/login", "https://[broken/login"):
            self.assertEqual(_channels_profile_route(url), "other")


if __name__ == "__main__":
    unittest.main()
