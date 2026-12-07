"""本账号公开视频同步，复用既有空间 WBI 接口；最多读取五页，不保证全历史。"""
from __future__ import annotations

from .api import ARC_SEARCH_URL, NAV_URL, BiliApiError, BiliClient
from .qrlogin import cookies_dict

WORK_SYNC_SCOPE = "仅同步空间公开视频，最多读取5页（150条），不保证全历史；未返回的旧作品不会删除"


async def _data(client: BiliClient, url: str, params: dict | None = None) -> dict:
    await client._ensure_buvid()
    if params is not None:
        params = await client.sign(params)
    payload = await client._raw_payload("GET", url, params=params)
    if not isinstance(payload, dict) or type(payload.get("code")) is not int:
        raise BiliApiError("作品响应格式异常")
    if payload["code"] != 0:
        raise BiliApiError("作品接口读取失败", payload["code"])
    if not isinstance(payload.get("data"), dict):
        raise BiliApiError("作品响应缺少数据")
    return payload["data"]


def _number(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _normalize(row: dict) -> dict:
    cover = str(row.get("pic") or "")
    if cover.startswith("//"):
        cover = "https:" + cover
    return {
        "item_id": row["bvid"], "desc": str(row.get("title") or "").strip(),
        "media_type": "video", "cover_url": cover,
        "create_time": _number(row.get("created")),
        **({"comment_count": _number(row["comment"])} if "comment" in row else {}),
        **({"collect_count": _number(row["favorites"])} if "favorites" in row else {}),
        **({"play_count": _number(row["play"])} if "play" in row else {}),
        "status": "公开",
    }


def bilibili_account_uid(account) -> str:
    """规范 UID 优先；历史 sec_uid 仅接受数字且不允许与规范身份冲突。"""
    uid = str(getattr(account, "uid", "") or "").strip()
    legacy = str(getattr(account, "sec_uid", "") or "").strip()
    if uid and legacy and uid != legacy:
        return ""
    value = uid or legacy
    return value if value.isdigit() and int(value) > 0 else ""


async def verify_bilibili_identity(client: BiliClient, uid: str, *, nav: dict | None = None) -> str:
    """验证当前 Cookie 属于原账号；平台/网络异常交由调用方安全分类。"""
    uid = str(uid or "").strip()
    if not uid.isdigit() or int(uid) <= 0:
        return "identity_mismatch:B站账号UID缺失或不一致"
    cookie_uid = client.cookies.get("DedeUserID")
    if cookie_uid and cookie_uid != uid:
        return "identity_mismatch:B站凭据与原账号UID不一致"
    if nav is None:
        nav = await _data(client, NAV_URL)
    if nav.get("isLogin") is False:
        return "auth:logged_out:B站登录态失效，请重新登录"
    if nav.get("isLogin") is not True or not str(nav.get("mid") or "").isdigit():
        return "read_failure:B站身份响应异常"
    if str(nav["mid"]) != uid:
        return "identity_mismatch:B站当前登录账号与原账号UID不一致"
    return ""


async def fetch_bilibili_account_works(cookie: str, uid: str, *, ua: str = "",
                                       proxy: str = "", timeout: float = 20.0,
                                       max_pages: int = 5) -> tuple[list[dict], str]:
    """验证 Cookie 所属 UID 后读取有界空间列表；任何中途失败均不伪造空成功。"""
    uid = str(uid or "").strip()
    if not uid.isdigit() or int(uid) <= 0:
        return [], "missing_uid:账号缺少有效的B站UID，请先刷新资料"
    cookies = cookies_dict(cookie)
    if not cookies.get("SESSDATA"):
        return [], "auth:logged_out:B站登录凭据缺失，请重新登录"
    cookie_uid = cookies.get("DedeUserID")
    if cookie_uid and cookie_uid != uid:
        return [], "identity_mismatch:B站凭据与原账号UID不一致"
    try:
        async with BiliClient(cookies, ua=ua, proxy=proxy, timeout=timeout) as client:
            identity_error = await verify_bilibili_identity(client, uid)
            if identity_error:
                return [], identity_error
            out, seen = [], set()
            for page in range(1, max(1, min(5, int(max_pages))) + 1):
                data = await _data(client, ARC_SEARCH_URL, {
                    "mid": uid, "ps": 30, "pn": page, "order": "pubdate",
                    "platform": "web", "web_location": 1550101,
                })
                listing, paging = data.get("list"), data.get("page")
                if not isinstance(listing, dict) or not isinstance(listing.get("vlist"), list):
                    raise BiliApiError("作品列表响应异常")
                if not isinstance(paging, dict) or type(paging.get("count")) is not int or paging["count"] < 0:
                    raise BiliApiError("作品分页响应异常")
                rows = listing["vlist"]
                if len(rows) > 30:
                    raise BiliApiError("作品分页大小异常")
                if not rows:
                    if paging["count"] > (page - 1) * 30:
                        raise BiliApiError("作品列表意外为空")
                    break
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(row.get("bvid"), str) or not row["bvid"].startswith("BV"):
                        raise BiliApiError("作品条目响应异常")
                    if row.get("mid") is not None and str(row["mid"]) != uid:
                        return [], "identity_mismatch:B站作品作者与原账号UID不一致"
                    if row["bvid"] not in seen:
                        out.append(_normalize(row))
                        seen.add(row["bvid"])
                if page * 30 >= paging["count"]:
                    break
            return out, "" if out else "empty"
    except BiliApiError as exc:
        if exc.category == "auth":
            return [], "auth:logged_out:B站登录态失效，请重新登录"
        if exc.category == "network":
            return [], "network:networkerror:B站网络连接失败，请稍后重试"
        if exc.category == "risk":
            return [], f"risk:verification_required:code={exc.code}:status={exc.status_code}:B站访问受限，请稍后重试"
        # HTTP 层的风控状态不会经过平台 JSON code。
        cause = exc.__cause__
        status = getattr(getattr(cause, "response", None), "status_code", None)
        if status in (403, 412, 429):
            return [], f"risk:{-status}:B站访问受限，请稍后重试"
        return [], "read_failure:B站作品读取失败，请稍后重试"
    except Exception:
        return [], "read_failure:B站作品读取失败，请稍后重试"
