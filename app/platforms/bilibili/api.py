"""B站 Web API 客户端：评论监控与手动回复。

B站 的 Web 接口（空间投稿、评论列表）现在普遍要求 **WBI 签名**：用 nav 返回的
``wbi_img.img_url/sub_url`` 拼出 mixin key，再对参数按 key 排序、过滤 ``!'()*``
后追加 ``wts`` 时间戳做 MD5，得到 ``w_rid``。这里按官方前端同样的算法实现。

评论列表优先走 ``/x/v2/reply/wbi/main``（新接口，带游标分页），失败时回退老的
``/x/v2/reply``（页码分页，字段结构一致）。回复走 ``/x/v2/reply/add``，必须带
``csrf``（= Cookie 里的 ``bili_jct``）。
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
from typing import Any

import httpx

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
FINGER_URL = "https://api.bilibili.com/x/frontend/finger/spi"
ARC_SEARCH_URL = "https://api.bilibili.com/x/space/wbi/arc/search"
VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
REPLY_MAIN_URL = "https://api.bilibili.com/x/v2/reply/wbi/main"
REPLY_LEGACY_URL = "https://api.bilibili.com/x/v2/reply"
REPLY_ADD_URL = "https://api.bilibili.com/x/v2/reply/add"

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 官方前端 wbi 混淆表（32 位 mixin key 由 img_key + sub_key 按此表重排）
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

# 需要登录态的接口错误码：-101 未登录 / -111 csrf 校验失败 / -352 风控校验失败
AUTH_CODES = {-101}
RISK_CODES = {-352, -401, -412, -509, -799}


class BiliApiError(RuntimeError):
    """B站接口错误，code 为平台返回码（网络错误时为 None）。"""

    def __init__(self, message: str, code: int | None = None, *,
                 status_code: int | None = None, network: bool = False):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.network = network

    @property
    def category(self) -> str:
        if self.status_code in {403, 412, 429} or self.code in RISK_CODES:
            return "risk"
        if self.status_code == 401 or self.code in AUTH_CODES:
            return "auth"
        if self.network or (self.status_code is not None and self.status_code >= 500):
            return "network"
        return "business"


def _headers(cookies: dict[str, str]) -> dict[str, str]:
    return {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }


def _strip_invalid(value: Any) -> str:
    return "".join(ch for ch in str(value) if ch not in "!'()*")


class BiliClient:
    """一个账号（一份 Cookie）的 B站 只读/写操作封装。"""

    def __init__(self, cookies: dict[str, str], *, ua: str = "",
                 proxy: str = "", timeout: float = 20.0):
        self.cookies = {str(k): str(v) for k, v in (cookies or {}).items() if k and v}
        self.ua = ua or DEFAULT_UA
        self.timeout = timeout
        headers = _headers(self.cookies)
        if ua:
            headers["User-Agent"] = ua
        self._client = httpx.AsyncClient(
            timeout=timeout, headers=headers, follow_redirects=True,
            proxy=(proxy or None), cookies=dict(self.cookies),
        )
        self._mixin: tuple[str, float] = ("", 0.0)
        self._buvid_ready = False

    async def __aenter__(self) -> "BiliClient":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        try:
            await self._client.aclose()
        except Exception:  # noqa: BLE001
            pass

    async def _ensure_buvid(self) -> None:
        """补齐 buvid3/buvid4 设备指纹 Cookie。

        没有这两个 Cookie 时，连未登录的 nav 都会返回 -101「账号未登录」，
        WBI 密钥也就取不到。用官方 finger/spi 接口补一次即可。
        """
        if self._buvid_ready:
            return
        self._buvid_ready = True
        if self.cookies.get("buvid3") or self._client.cookies.get("buvid3"):
            return
        try:
            resp = await self._client.get(FINGER_URL)
            data = (resp.json() or {}).get("data") or {}
        except Exception:  # noqa: BLE001
            return
        for name, key in (("buvid3", "b_3"), ("buvid4", "b_4")):
            value = data.get(key)
            if not value:
                continue
            self.cookies[name] = str(value)
            try:
                self._client.cookies.set(name, str(value), domain=".bilibili.com")
            except Exception:  # noqa: BLE001
                pass

    # ── 签名 ──────────────────────────────────────────────
    async def mixin_key(self) -> str:
        now = time.time()
        if self._mixin[0] and now - self._mixin[1] < 3600:
            return self._mixin[0]
        # 注意：未登录时 nav 会返回 -101，但 data.wbi_img 依然在，所以这里容错取值
        data = await self._nav_data()
        wbi = data.get("wbi_img") or {}
        img = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
        sub = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
        if not img or not sub:
            raise BiliApiError("B站 WBI 签名响应异常，请稍后重试")
        origin = img + sub
        key = "".join(origin[i] for i in MIXIN_KEY_ENC_TAB if i < len(origin))[:32]
        self._mixin = (key, now)
        return key

    async def sign(self, params: dict[str, Any]) -> dict[str, Any]:
        key = await self.mixin_key()
        signed = {k: v for k, v in params.items() if v is not None}
        signed["wts"] = int(time.time())
        cleaned = {k: _strip_invalid(signed[k]) for k in sorted(signed)}
        query = urllib.parse.urlencode(cleaned)
        signed["w_rid"] = hashlib.md5((query + key).encode()).hexdigest()
        return signed

    # ── 基础请求 ──────────────────────────────────────────
    async def _raw_payload(self, method: str, url: str, *,
                           params: dict | None = None,
                           data: dict | None = None) -> dict:
        """发请求并返回完整 JSON（不校验 code）。"""
        try:
            resp = await self._client.request(method, url, params=params, data=data)
            resp.raise_for_status()
            payload = resp.json()
        except httpx.HTTPStatusError as exc:
            raise BiliApiError("B站接口 HTTP 请求失败", status_code=exc.response.status_code) from None
        except httpx.HTTPError:
            raise BiliApiError("B站接口网络请求失败", network=True) from None
        except ValueError:
            raise BiliApiError("B站接口响应不是有效 JSON") from None
        if not isinstance(payload, dict):
            raise BiliApiError("B站接口响应格式异常")
        return payload

    async def _nav_data(self) -> dict:
        """取 nav 的 data（未登录也返回 wbi_img，只用于签名取密钥）。"""
        await self._ensure_buvid()
        payload = await self._raw_payload("GET", NAV_URL)
        code = payload.get("code")
        if type(code) is not int:
            raise BiliApiError("B站签名响应缺少有效业务码")
        if code not in {0, -101}:
            raise BiliApiError("B站签名接口请求失败", code)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise BiliApiError("B站签名响应缺少数据")
        return data

    async def _request(self, method: str, url: str, *,
                       params: dict | None = None, data: dict | None = None,
                       wbi: bool = False) -> dict:
        params = dict(params or {})
        if wbi:
            params = await self.sign(params)
        await self._ensure_buvid()
        payload = await self._raw_payload(method, url, params=params, data=data)
        code = payload.get("code")
        if type(code) is not int:
            raise BiliApiError("B站接口响应缺少有效业务码")
        if code != 0:
            raise BiliApiError("B站接口业务请求失败", code)
        data_obj = payload.get("data")
        if not isinstance(data_obj, dict):
            raise BiliApiError("B站接口响应缺少有效数据")
        return data_obj

    # ── 账号 / 作品 ───────────────────────────────────────
    async def nav_info(self) -> dict:
        return await self._request("GET", NAV_URL)

    async def user_videos(self, mid: str, *, limit: int = 30,
                          days: int = 0) -> list[dict]:
        """UP 主近期投稿（order=pubdate）。days>0 时只保留最近 N 天。"""
        mid = str(mid or "").strip()
        if not mid.isdigit():
            raise BiliApiError("B站 UID 无效")
        limit = max(1, min(100, int(limit or 30)))
        out: list[dict] = []
        page = 1
        cutoff = int(time.time()) - int(days) * 86400 if days and days > 0 else 0
        while len(out) < limit and page <= 5:
            data = await self._request("GET", ARC_SEARCH_URL, params={
                "mid": mid, "ps": 30, "pn": page, "order": "pubdate",
                "platform": "web", "web_location": 1550101,
            }, wbi=True)
            rows = ((data.get("list") or {}).get("vlist") or [])
            if not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                created = int(row.get("created") or 0)
                if cutoff and created and created < cutoff:
                    return out[:limit]
                bvid = str(row.get("bvid") or "")
                if not bvid:
                    continue
                out.append({
                    "bvid": bvid,
                    "aid": str(row.get("aid") or ""),
                    "title": str(row.get("title") or ""),
                    "comment_count": int(row.get("comment") or 0),
                    "created": created,
                })
                if len(out) >= limit:
                    break
            page += 1
        return out[:limit]

    async def video_info(self, bvid: str) -> dict:
        data = await self._request("GET", VIEW_URL, params={"bvid": bvid})
        stat = data.get("stat") or {}
        return {
            "bvid": str(data.get("bvid") or bvid),
            "aid": str(data.get("aid") or ""),
            "title": str(data.get("title") or ""),
            "comment_count": int(stat.get("reply") or 0),
            "owner": (data.get("owner") or {}).get("name") or "",
            "owner_mid": str((data.get("owner") or {}).get("mid") or ""),
        }

    # ── 评论 ─────────────────────────────────────────────
    async def comments(self, aid: str, *, max_pages: int = 3,
                       ps: int = 20) -> list[dict]:
        """拉取一条视频的评论（含楼中楼，拍平返回原始行）。"""
        aid = str(aid or "").strip()
        if not aid:
            raise BiliApiError("缺少视频 aid，无法读取评论")
        try:
            return await self._comments_wbi(aid, max_pages=max_pages, ps=ps)
        except BiliApiError as exc:
            if exc.category in ("auth", "risk", "network"):
                raise
            return await self._comments_legacy(aid, max_pages=max_pages, ps=ps)

    async def _comments_wbi(self, aid: str, *, max_pages: int, ps: int) -> list[dict]:
        rows: list[dict] = []
        offset = ""
        for _ in range(max(1, min(10, max_pages))):
            data = await self._request("GET", REPLY_MAIN_URL, params={
                "oid": aid, "type": 1, "mode": 3, "plat": 1,
                "pagination_str": json.dumps({"offset": offset}, separators=(",", ":")),
                "web_location": 1315875,
            }, wbi=True)
            batch = self._flatten_page(data)
            rows.extend(batch)
            cursor = data.get("cursor") or {}
            if cursor.get("is_end"):
                break
            next_offset = ((cursor.get("pagination_reply") or {}).get("next_offset") or "")
            if not next_offset or next_offset == offset:
                break
            offset = next_offset
        return rows

    async def _comments_legacy(self, aid: str, *, max_pages: int, ps: int) -> list[dict]:
        rows: list[dict] = []
        for page in range(1, max(1, min(10, max_pages)) + 1):
            data = await self._request("GET", REPLY_LEGACY_URL, params={
                "oid": aid, "type": 1, "pn": page, "ps": ps, "sort": 2,
            })
            batch = self._flatten_page(data)
            rows.extend(batch)
            page_info = data.get("page") or {}
            count = int(page_info.get("count") or 0)
            size = int(page_info.get("size") or ps) or ps
            if not batch or page * size >= count:
                break
        return rows

    @staticmethod
    def _flatten_page(data: dict) -> list[dict]:
        """把一页评论（置顶 + 主楼 + 楼中楼）拍平成统一的行列表。"""
        if "replies" not in data or not isinstance(data.get("replies"), (list, type(None))):
            raise BiliApiError("B站评论列表响应异常")
        if not isinstance(data.get("top_replies"), (list, type(None))):
            raise BiliApiError("B站置顶评论响应异常")
        out: list[dict] = []

        def push(row: dict) -> None:
            if not isinstance(row, dict):
                return
            out.append(row)
            for reply in (row.get("replies") or []):
                if isinstance(reply, dict):
                    out.append(reply)

        for row in (data.get("top_replies") or []):
            push(row)
        for row in (data.get("replies") or []):
            push(row)
        return out

    # ── 写操作 ───────────────────────────────────────────
    async def reply(self, aid: str, text: str, *, root: str = "",
                    parent: str = "") -> str:
        """发评论 / 回复。root+parent 都填表示回复某条评论。返回新评论 rpid。"""
        text = (text or "").strip()
        if not text:
            raise BiliApiError("回复内容不能为空")
        csrf = self.cookies.get("bili_jct") or ""
        if not csrf:
            raise BiliApiError("缺少 bili_jct（csrf 令牌），请重新扫码登录 B站")
        payload = {
            "oid": str(aid), "type": "1", "message": text,
            "plat": "1", "csrf": csrf,
        }
        if root:
            payload["root"] = str(root)
            payload["parent"] = str(parent or root)
        data = await self._request("POST", REPLY_ADD_URL, data=payload)
        return str(data.get("rpid_str") or data.get("rpid") or "")


def parse_comment(row: dict, *, aweme_id: str) -> dict:
    """B站 评论行 -> CommentRecord 字段（不含 platform/watch_id/aweme_id）。"""
    content = row.get("content") or {}
    member = row.get("member") or {}
    rpid = str(row.get("rpid_str") or row.get("rpid") or "")
    parent_raw = str(row.get("parent_str") or row.get("parent") or "")
    parent = "" if parent_raw in ("", "0") else parent_raw
    control = row.get("reply_control") or {}
    location = str(control.get("location") or "")
    ip_label = location.split("：", 1)[-1].split(":", 1)[-1].strip() if location else ""
    return {
        "comment_id": rpid,
        "text": str(content.get("message") or ""),
        "user_nickname": str(member.get("uname") or ""),
        "user_sec_uid": str(member.get("mid") or ""),
        "like_count": int(row.get("like") or 0),
        "create_time": int(row.get("ctime") or 0),
        "reply_to": parent,
        "ip_label": ip_label,
    }


def parse_target_id(text: str) -> dict:
    """从链接 / BV 号 / UID / 空间地址里解析出 {bvid, mid}。"""
    import re

    text = (text or "").strip()
    out = {"bvid": "", "mid": ""}
    if not text:
        return out
    m = re.search(r"(BV[0-9A-Za-z]{10})", text)
    if m:
        out["bvid"] = m.group(1)
    m = re.search(r"space\.bilibili\.com/(\d+)", text)
    if m:
        out["mid"] = m.group(1)
    if not out["mid"]:
        m = re.search(r"(?:^|\s)(\d{3,12})(?:\s|$)", text)
        if m:
            out["mid"] = m.group(1)
    return out


SHORT_LINK_HOSTS = ("b23.tv", "bili2233.cn", "bili22.cn", "bili23.cn")


def find_short_link(text: str) -> str:
    """从分享文案里找出 B站 短链（App 分享默认给 b23.tv）。"""
    import re

    m = re.search(r"https?://[^\s\"'<>]*?(?:%s)[^\s\"'<>]*" % "|".join(
        h.replace(".", r"\.") for h in SHORT_LINK_HOSTS), text or "")
    return m.group(0) if m else ""


async def resolve_short_link(url: str, *, proxy: str = "") -> str:
    """跟随短链 302，返回最终 URL（失败返回空串）。"""
    if not url:
        return ""
    try:
        async with httpx.AsyncClient(
                timeout=15.0, follow_redirects=True,
                headers={"User-Agent": DEFAULT_UA,
                         "Referer": "https://www.bilibili.com/"},
                proxy=(proxy or None)) as client:
            resp = await client.get(url)
            return str(resp.url)
    except Exception:  # noqa: BLE001
        return ""
