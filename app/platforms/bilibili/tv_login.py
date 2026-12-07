"""为现有B站账号升级TV OAuth；不创建账号、不启动投稿。"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable

from fastapi import APIRouter, HTTPException
from sqlalchemy import update
from sqlmodel import Session

from ...db import get_session
from ...models import DouyinAccount
from . import qrlogin
from .login import bilibili_storage_state


@dataclass
class Authorization:
    account_id: int
    uid: str
    created_at: object
    cookie: str = field(repr=False)
    storage_state: str = field(repr=False)
    proxy: str = field(repr=False)
    auth_code: str = field(repr=False)
    expires_at: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class TVLoginService:
    def __init__(self, session_factory: Callable[[], Session] = get_session):
        self.session_factory = session_factory
        self.tasks: dict[str, Authorization] = {}

    def _prune(self):
        for task_id, task in list(self.tasks.items()):
            if task.expires_at <= time.monotonic():
                self.tasks.pop(task_id, None)

    async def start(self, account_id: int) -> dict:
        self._prune()
        with self.session_factory() as session:
            account = session.get(DouyinAccount, account_id)
            if not account or account.platform != "bilibili":
                raise qrlogin.BilibiliLoginError("原B站账号不存在")
            uid = account.uid
            if not uid or not uid.isascii() or not uid.isdigit() or int(uid) <= 0:
                raise qrlogin.BilibiliLoginError("原账号缺少有效UID，禁止升级授权")
            old_mid = qrlogin.cookies_dict(account.cookie).get("DedeUserID")
            if old_mid and old_mid != uid:
                raise qrlogin.BilibiliLoginError("原账号UID与Cookie账号不匹配，禁止升级授权")
            snapshot = (account.created_at, account.cookie, account.storage_state, account.proxy)
        qr = await qrlogin.start_tv_qr(proxy=snapshot[3])
        task_id = secrets.token_urlsafe(32)
        self.tasks[task_id] = Authorization(
            account_id, uid, *snapshot, qr["auth_code"], time.monotonic() + qr["expires_in"],
        )
        return {"task_id": task_id, "account_id": account_id, "uid": uid,
                "image": qr["image"], "url": qr["url"], "expires_in": qr["expires_in"]}

    async def poll(self, account_id: int, task_id: str) -> dict:
        self._prune()
        task = self.tasks.get(task_id)
        if task is None or task.account_id != account_id:
            return {"status": "expired", "error": "授权任务不存在、已结束或账号不匹配"}
        async with task.lock:
            if self.tasks.get(task_id) is not task or task.expires_at <= time.monotonic():
                return {"status": "expired", "error": "授权任务已结束，请重新扫码"}
            try:
                result = await qrlogin.poll_tv_qr(task.auth_code, proxy=task.proxy)
                if result["state"] != "confirmed":
                    if result["state"] == "expired":
                        self.tasks.pop(task_id, None)
                    return {"status": result["state"], "account_id": account_id}
                credentials = result["credentials"]
                # 即使替换了传输实现，也不得绕过原生凭据及三方身份核验。
                await qrlogin.ensure_biliup_credentials(credentials)
                cookie_mid = qrlogin.cookies_dict(json.dumps(credentials)).get("DedeUserID")
                if str(credentials["token_info"]["mid"]) != task.uid or cookie_mid != task.uid:
                    raise qrlogin.BilibiliLoginError("扫码账号与原账号不匹配，未保存任何凭据")
                cookie = json.dumps(credentials, ensure_ascii=False)
                storage = bilibili_storage_state(cookie)
                with self.session_factory() as session:
                    statement = update(DouyinAccount).where(
                        DouyinAccount.id == account_id,
                        DouyinAccount.platform == "bilibili",
                        DouyinAccount.uid == task.uid,
                        DouyinAccount.created_at == task.created_at,
                        DouyinAccount.cookie == task.cookie,
                        DouyinAccount.storage_state == task.storage_state,
                        DouyinAccount.proxy == task.proxy,
                    ).values(cookie=cookie, storage_state=storage)
                    changed = session.execute(statement)
                    if changed.rowcount != 1:
                        session.rollback()
                        raise qrlogin.BilibiliLoginError("原账号已变更或删除，授权未覆盖，请重新扫码")
                    session.commit()
                self.tasks.pop(task_id, None)
                return {"status": "confirmed", "account_id": account_id, "uid": task.uid,
                        "reused": True, "message": "原账号投稿授权已升级，未执行投稿"}
            except qrlogin.BilibiliLoginError:
                self.tasks.pop(task_id, None)
                raise
            except Exception:
                self.tasks.pop(task_id, None)
                raise qrlogin.BilibiliLoginError("保存B站TV授权失败，未执行投稿，请重新扫码") from None


service = TVLoginService()
router = APIRouter()


@router.post("/api/accounts/{account_id}/bilibili/tv-qr/start")
async def start_tv_authorization(account_id: int):
    try:
        return await service.start(account_id)
    except qrlogin.BilibiliLoginError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/api/accounts/{account_id}/bilibili/tv-qr/poll")
async def poll_tv_authorization(account_id: int, task_id: str):
    try:
        return await service.poll(account_id, task_id)
    except qrlogin.BilibiliLoginError as exc:
        raise HTTPException(400, str(exc)) from None
