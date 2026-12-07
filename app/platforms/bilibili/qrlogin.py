"""B站扫码登录：官方 passport 二维码接口，全程不需要浏览器。

流程：
1. :func:`start_qr`   向 ``passport.bilibili.com`` 申请 ``qrcode_key`` + 登录 URL，
   并把它渲染成 PNG data URL，前端直接 ``<img src>`` 展示；
2. :func:`poll_qr`    轮询扫码状态：
   ``86101`` 未扫码 / ``86090`` 已扫码待确认 / ``0`` 成功 / ``86038`` 二维码失效；
3. :func:`fetch_nav`  用拿到的 Cookie 拉 ``nav`` 取昵称、UID、头像；
4. :func:`build_biliup_cookie` 保存 Web cookie JSON，Web API 可直接使用；
   投稿前通过独立TV扫码授权流程取得 biliup 必需的 OAuth 凭据。

设计要点：轮询状态由 ``qrcode_key`` 承载，服务端无需保持会话，因此每次轮询用
短连接即可；成功那次响应的 ``Set-Cookie`` 才是真正的登录态，直接解析出来。
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import urlencode
from io import BytesIO
from typing import Any

import httpx

PASSPORT_GENERATE = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
PASSPORT_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
NAV_URL = "https://api.bilibili.com/x/web-interface/nav"

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 扫码状态 -> 前端可读状态。86101/86090 之外的失败统一按 expired 处理由调用方决定。
STATE_MAP = {
    0: "confirmed",
    86101: "waiting",
    86090: "scanned",
    86038: "expired",
}

# 登录后真正需要落库的 Cookie（其余如 buvid 系列用于风控识别，取到就一起存）
CORE_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")


class BilibiliLoginError(RuntimeError):
    """扫码登录过程中的可读错误。"""


def _headers(referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    return {
        "User-Agent": DEFAULT_UA,
        "Referer": referer,
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }


def _client(proxy: str = "", timeout: float = 15.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=timeout,
        headers=_headers(),
        follow_redirects=True,
        proxy=(proxy or None),
    )


def qr_png_data_url(text: str, *, box_size: int = 8, border: int = 2) -> str:
    """把登录 URL 渲染成 PNG data URL（前端直接 img src）。"""
    try:
        import qrcode  # 延迟导入：缺依赖时不影响账号表等其他功能
    except Exception as exc:  # noqa: BLE001
        raise BilibiliLoginError(
            "缺少二维码依赖，请先执行 pip install qrcode（或 pip install -r requirements.txt）"
        ) from exc
    img = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=max(2, int(box_size)),
        border=max(0, int(border)),
    )
    img.add_data(text)
    img.make(fit=True)
    buf = BytesIO()
    img.make_image(fill_color="black", back_color="white").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _cookies_from_response(resp: httpx.Response) -> dict[str, str]:
    """从响应里抠出全部 Set-Cookie（B站登录态就挂在这里）。"""
    out: dict[str, str] = {}
    try:
        raw_list = resp.headers.get_list("set-cookie")
    except AttributeError:  # 非 httpx.Headers 的兜底
        raw_list = [resp.headers.get("set-cookie", "")]
    for raw in raw_list:
        if not raw:
            continue
        first = raw.split(";", 1)[0]
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        name = name.strip()
        if name:
            out[name] = value.strip()
    for name, value in resp.cookies.items():
        out.setdefault(name, value)
    return out


async def start_qr(proxy: str = "") -> dict:
    """申请一张登录二维码，返回 {qrcode_key, url, image, expires_in}。"""
    try:
        async with _client(proxy) as client:
            resp = await client.get(PASSPORT_GENERATE)
            resp.raise_for_status()
            payload = resp.json()
    except BilibiliLoginError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BilibiliLoginError(f"无法连接 B站 登录服务：{exc}") from exc
    if int(payload.get("code") or 0) != 0:
        raise BilibiliLoginError(f"申请二维码失败：{payload.get('message') or payload.get('code')}")
    data = payload.get("data") or {}
    url = str(data.get("url") or "")
    key = str(data.get("qrcode_key") or "")
    if not url or not key:
        raise BilibiliLoginError("申请二维码失败：返回数据不完整")
    return {
        "qrcode_key": key,
        "url": url,
        "image": qr_png_data_url(url),
        "expires_in": 180,
    }


async def poll_qr(qrcode_key: str, proxy: str = "") -> dict:
    """轮询一次扫码状态。成功时返回 Cookie 与用户资料。"""
    if not qrcode_key:
        raise BilibiliLoginError("缺少二维码标识，请重新发起登录")
    try:
        async with _client(proxy) as client:
            resp = await client.get(PASSPORT_POLL, params={
                "qrcode_key": qrcode_key,
                "source": "main-fe-header",
            }, headers=_headers("https://www.bilibili.com/"))
            resp.raise_for_status()
            payload = resp.json()
    except BilibiliLoginError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BilibiliLoginError(f"轮询扫码状态失败：{exc}") from exc
    if int(payload.get("code") or 0) != 0:
        raise BilibiliLoginError(f"轮询扫码状态失败：{payload.get('message') or payload.get('code')}")

    data = payload.get("data") or {}
    code = int(data.get("code") or 0)
    state = STATE_MAP.get(code, "expired")
    result: dict[str, Any] = {
        "state": state,
        "message": str(data.get("message") or ""),
        "code": code,
        "refresh_token": str(data.get("refresh_token") or ""),
    }
    if state != "confirmed":
        return result

    cookies = _cookies_from_response(resp)
    if not cookies.get("SESSDATA"):
        raise BilibiliLoginError("登录已确认但未取到 SESSDATA，请重新扫码")
    profile = await fetch_nav(cookies, proxy=proxy, strict=False)
    result.update({
        "cookies": cookies,
        "profile": profile,
        "nickname": profile.get("uname") or "",
        "uid": str(profile.get("mid") or cookies.get("DedeUserID") or ""),
    })
    return result


async def fetch_nav(cookies: dict[str, str], *, proxy: str = "",
                    strict: bool = True) -> dict:
    """用 Cookie 调 nav 取账号资料；strict=True 时未登录直接抛错。"""
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if v)
    try:
        async with _client(proxy) as client:
            resp = await client.get(NAV_URL, headers={
                **_headers("https://www.bilibili.com/"),
                "Cookie": cookie_header,
            })
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        if strict:
            raise BilibiliLoginError(f"读取 B站 账号资料失败：{exc}") from exc
        return {}
    data = payload.get("data") or {}
    if not data.get("isLogin") and strict:
        raise BilibiliLoginError("登录态无效，请重新扫码")
    return data if isinstance(data, dict) else {}


def cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


def cookies_dict(text: str) -> dict[str, str]:
    """从 biliup cookie JSON（或 ``a=1; b=2`` 串）解析出 name->value。"""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except Exception:  # 不是 JSON：按 cookie 串解析
        out = {}
        for part in text.split(";"):
            if "=" in part:
                name, value = part.split("=", 1)
                if name.strip():
                    out[name.strip()] = value.strip()
        return out
    raw = None
    if isinstance(payload, dict):
        info = payload.get("cookie_info")
        if isinstance(info, dict):
            raw = info.get("cookies")
        if raw is None:
            raw = payload.get("cookies")
    if not isinstance(raw, list):
        return {}
    out = {}
    for item in raw:
        if isinstance(item, dict) and item.get("name"):
            out[str(item["name"])] = str(item.get("value") or "")
    return out


def build_biliup_cookie(cookies: dict[str, str], *, mid: str = "",
                        refresh_token: str = "", uname: str = "") -> str:
    """保存Web登录凭据；投稿授权需由用户为原账号明确发起TV扫码升级。"""
    rows = []
    for name, value in cookies.items():
        if not value:
            continue
        rows.append({
            "name": name,
            "value": value,
            "domain": ".bilibili.com",
            "path": "/",
            "expires": 0,
            "http_only": name in ("SESSDATA",),
            "secure": True,
        })
    if not rows:
        raise BilibiliLoginError("Cookie 为空，请重新扫码登录")
    payload = {
        "cookie_info": {"cookies": rows, "domains": [".bilibili.com"]},
        "sso": [
            "https://passport.bilibili.com/api/v2/sso",
            "https://passport.biligame.com/api/v2/sso",
            "https://passport.bilibili.com/x/passport-login/web/sso",
        ],
        "web_refresh_token": refresh_token or "",
        "mid": int(mid) if str(mid).isdigit() else 0,
        "platform": "Web",
        "uname": uname or "",
    }
    return json.dumps(payload, ensure_ascii=False)


# 与 biliup v1.3.5 credential.rs 的公开 BiliTV 客户端签名参数保持一致。
_TV_APPKEY = "4409e2ce8ffd12b8"
_TV_APPSEC = "59b43e04ad6965f34319062b478f83dd"
_TV_ROOT = "https://passport.bilibili.com/x/passport-tv-login"


def _tv_form(**fields: Any) -> dict:
    form = {"appkey": _TV_APPKEY, "local_id": "0", "ts": int(time.time()), **fields}
    encoded = urlencode(sorted(form.items()))
    form["sign"] = hashlib.md5((encoded + _TV_APPSEC).encode()).hexdigest()
    return form


async def ensure_biliup_credentials(payload: dict) -> dict:
    """只校验原生OAuth凭据；Web凭据必须经用户明确扫码升级。"""
    cookies = cookies_dict(json.dumps(payload))
    if not cookies.get("SESSDATA", "").strip() or not cookies.get("bili_jct", "").strip():
        raise BilibiliLoginError("B站凭据缺少 SESSDATA 或 bili_jct，请重新扫码登录")
    expected_mid = cookies.get("DedeUserID", "")
    if not expected_mid.isascii() or not expected_mid.isdigit() or int(expected_mid) <= 0:
        raise BilibiliLoginError("B站凭据缺少有效 DedeUserID，无法核验授权账号，请重新扫码登录")
    token = payload.get("token_info")
    if (payload.get("platform") in (None, "Android", "BiliTV")
            and isinstance(token, dict)
            and isinstance(token.get("access_token"), str)
            and token["access_token"].strip()
            and isinstance(token.get("refresh_token"), str)
            and token["refresh_token"].strip()
            and token["access_token"] != token["refresh_token"]
            and type(token.get("mid")) is int and token["mid"] > 0
            and type(token.get("expires_in")) is int and token["expires_in"] > 0
            and isinstance(payload.get("sso"), list)
            and isinstance(payload.get("cookie_info"), dict)):
        rows = payload["cookie_info"].get("cookies")
        if (str(token["mid"]) != expected_mid or not isinstance(rows, list)
                or any(str(row.get("value") or "") != expected_mid for row in rows
                       if isinstance(row, dict) and row.get("name") == "DedeUserID")):
            raise BilibiliLoginError("B站投稿凭据账号不匹配，已停止投稿")
        # 这里只确认格式；CLI 仍须在线 validate_tokens，不把结构检查当认证成功。
        return payload

    raise BilibiliLoginError(
        "网页登录有效不代表已有投稿授权，现有 Web 扫码不足；"
        "请为原账号发起 biliup 原生 OAuth 扫码授权并在官方客户端确认，未执行投稿。"
    )


async def _tv_post(path: str, *, proxy: str = "", **fields: Any) -> dict:
    try:
        async with _client(proxy=proxy) as client:
            client.follow_redirects = False
            client.headers.pop("Origin", None)
            client.headers["Accept"] = "*/*"
            client.headers["User-Agent"] = (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/63.0.3239.108"
            )
            resp = await client.post(_TV_ROOT + path, data=_tv_form(**fields))
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or type(payload.get("code")) is not int:
                raise BilibiliLoginError("B站TV授权返回格式异常，请重新扫码登录")
            return payload
    except BilibiliLoginError:
        raise
    except Exception:
        raise BilibiliLoginError("B站TV授权请求失败，请稍后重试") from None


async def start_tv_qr(proxy: str = "") -> dict:
    """申请官方TV二维码；auth_code仅交给服务端会话保管。"""
    from urllib.parse import urlsplit
    payload = await _tv_post("/qrcode/auth_code", proxy=proxy)
    data = payload.get("data")
    if payload["code"] != 0 or not isinstance(data, dict):
        raise BilibiliLoginError("申请B站TV授权二维码失败，请重新扫码登录")
    auth_code, url = data.get("auth_code"), data.get("url")
    if not isinstance(auth_code, str) or not auth_code or not isinstance(url, str):
        raise BilibiliLoginError("B站TV授权二维码数据不完整")
    try:
        parsed = urlsplit(url)
        official = (parsed.scheme == "https" and parsed.hostname in
                    {"passport.bilibili.com", "www.bilibili.com"} and not parsed.username
                    and not parsed.password and parsed.port in (None, 443))
    except ValueError:
        official = False
    if not official:
        raise BilibiliLoginError("B站TV授权二维码地址不是官方HTTPS地址")
    return {"auth_code": auth_code, "url": url, "image": qr_png_data_url(url), "expires_in": 180}


async def poll_tv_qr(auth_code: str, proxy: str = "") -> dict:
    """只轮询官方扫码结果，不代替用户执行确认。"""
    payload = await _tv_post("/qrcode/poll", proxy=proxy, auth_code=auth_code)
    code = payload["code"]
    states = {86039: "waiting", 86090: "scanned", 86038: "expired", 86040: "expired"}
    if code in states:
        return {"state": states[code], "code": code}
    if code != 0:
        raise BilibiliLoginError(f"B站TV扫码授权失败（错误码 {code}），请重新扫码登录")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise BilibiliLoginError("B站TV扫码授权数据不完整，请重新扫码登录")
    credentials = {**data, "platform": "BiliTV"}
    await ensure_biliup_credentials(credentials)
    return {"state": "confirmed", "credentials": credentials}


def now_ts() -> int:
    return int(time.time())
