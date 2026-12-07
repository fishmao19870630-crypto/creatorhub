import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.platforms.bilibili.api import BiliApiError, BiliClient, NAV_URL
from app.risk import RiskCategory, classify_platform_error


class BiliApiSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, response):
        if response._request is None:
            response.request = httpx.Request("GET", NAV_URL)
        async with BiliClient({"buvid3": "device"}) as client:
            with patch.object(client._client, "request", AsyncMock(return_value=response)):
                return await client.nav_info()

    async def test_http_classification_and_secret_redaction(self):
        for status, category in [(401, "auth"), (403, "risk"), (412, "risk"),
                                 (429, "risk"), (500, "network"), (503, "network")]:
            response = httpx.Response(status, request=httpx.Request("GET", NAV_URL + "?token=secret"))
            with self.assertRaises(BiliApiError) as caught:
                await self.request(response)
            error = caught.exception
            self.assertEqual((error.category, error.status_code), (category, status))
            self.assertNotIn("secret", str(error))
            self.assertEqual(classify_platform_error(error)[0], RiskCategory(category))

    async def test_network_exception_is_safe(self):
        async with BiliClient({"buvid3": "device"}) as client:
            with patch.object(client._client, "request", AsyncMock(side_effect=httpx.ReadTimeout("token=secret"))):
                with self.assertRaises(BiliApiError) as caught:
                    await client.nav_info()
            self.assertEqual(caught.exception.category, "network")
            self.assertNotIn("secret", str(caught.exception))

    async def test_invalid_shapes_never_auth_or_success(self):
        for payload in [{}, {"code": None}, {"code": False}, {"code": "0"},
                        {"code": 0}, {"code": 0, "data": []}, []]:
            response = httpx.Response(200, json=payload)
            with self.assertRaises(BiliApiError) as caught:
                await self.request(response)
            self.assertEqual(caught.exception.category, "business")
        with self.assertRaises(BiliApiError) as caught:
            await self.request(httpx.Response(200, text="secret"))
        self.assertEqual(caught.exception.category, "business")

    async def test_business_message_not_reflected_and_csrf_not_auth(self):
        for code, category in [(-111, "business"), (-101, "auth"), (-412, "risk")]:
            with self.assertRaises(BiliApiError) as caught:
                await self.request(httpx.Response(200, json={"code": code, "message": "SESSDATA=secret"}))
            self.assertEqual(caught.exception.category, category)
            self.assertNotIn("secret", str(caught.exception))

    async def test_missing_wbi_does_not_recommend_login(self):
        async with BiliClient({"buvid3": "device"}) as client:
            with patch.object(client, "_nav_data", AsyncMock(return_value={})):
                with self.assertRaises(BiliApiError) as caught:
                    await client.mixin_key()
            self.assertEqual(caught.exception.category, "business")
            self.assertNotIn("扫码", str(caught.exception))

    async def test_risk_and_network_do_not_fallback(self):
        for error in [BiliApiError("安全错误", status_code=412), BiliApiError("安全错误", network=True)]:
            async with BiliClient({"buvid3": "device"}) as client:
                with patch.object(client, "_comments_wbi", AsyncMock(side_effect=error)), \
                        patch.object(client, "_comments_legacy", AsyncMock()) as legacy:
                    with self.assertRaises(BiliApiError):
                        await client.comments("1")
                    legacy.assert_not_awaited()

    def test_empty_comments_require_explicit_shape(self):
        self.assertEqual(BiliClient._flatten_page({"replies": None}), [])
        with self.assertRaises(BiliApiError):
            BiliClient._flatten_page({})
