"""B站登录辅助：校验 biliup cookie JSON，并转换为 Playwright storage_state。

B站登录由 ``biliup login -u <file>`` 完成，产物是一个 cookie JSON 文件，形如：
    {"cookie_info": {"cookies": [{"name": "...", "value": "...", ...}]}}
或直接 ``{"cookies": [...]}``。这里提供解析与转换，供账号入库使用。
"""
from __future__ import annotations

import json
from typing import Any


def _iter_cookies(payload: Any) -> list[dict]:
    raw = None
    if isinstance(payload, dict):
        info = payload.get("cookie_info")
        if isinstance(info, dict):
            raw = info.get("cookies")
        if raw is None:
            raw = payload.get("cookies")
    if not isinstance(raw, list):
        raise ValueError("B站 cookie 格式无效：缺少 cookies 列表")
    return [c for c in raw if isinstance(c, dict)]


def parse_biliup_cookie(text: str) -> dict:
    """解析并校验 biliup cookie JSON；非法时抛 ValueError。"""
    try:
        payload = json.loads(text or "")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"B站 cookie 不是合法 JSON：{exc}") from exc
    if not _iter_cookies(payload):
        raise ValueError("B站 cookie 为空，请重新登录")
    return payload


def bilibili_storage_state(text: str) -> str:
    """把 biliup cookie JSON 转成 SQLModel 存的 storage_state JSON 字符串。"""
    payload = parse_biliup_cookie(text)
    cookies = []
    for item in _iter_cookies(payload):
        name = item.get("name")
        value = item.get("value")
        if not name or value is None:
            continue
        cookies.append({
            "name": str(name),
            "value": str(value),
            "domain": str(item.get("domain") or ".bilibili.com"),
            "path": item.get("path") or "/",
            "httpOnly": bool(item.get("http_only", item.get("httpOnly", False))),
            "secure": bool(item.get("secure", True)),
            "sameSite": "Lax",
        })
    if not cookies:
        raise ValueError("B站 cookie 为空，请重新登录")
    return json.dumps({"cookies": cookies, "origins": []}, ensure_ascii=False)


def display_name(text: str) -> str:
    """尽量从 cookie/用户信息里取昵称，取不到返回空串。"""
    try:
        payload = parse_biliup_cookie(text)
    except ValueError:
        return ""
    for key in ("uname", "username", "nickname", "name"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    info = payload.get("token_info") or {}
    if isinstance(info, dict):
        value = info.get("uname")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""
