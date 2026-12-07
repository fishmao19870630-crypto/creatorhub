"""仅将已确认本人认证的运行期会话按作用域、原快照比较后保存。"""
from __future__ import annotations

import json
import time
from urllib.parse import urlsplit

from sqlalchemy import update

from ..db import get_session
from ..models import DouyinAccount


_SCOPE_FIELDS = {"web": "storage_state", "creator": "creator_storage_state"}
_CREATOR_COOKIES = {
    "galaxy_creator_session_id",
    "access-token-creator.xiaohongshu.com", "customer-sso-sid",
}


def session_baseline(identity) -> dict:
    return {
        "snapshots": dict(identity.session_snapshots),
        "user_id": identity.session_user_id,
        "profile_dir": identity.session_profile_dir,
        "browser_profile_dir": identity.profile_dir,
        "account_id": identity.account_id,
        "platform": identity.platform,
    }


def scoped_state(state: dict, platform: str, scope: str) -> str:
    """过滤其他站点数据；保留平台返回的原始有效期，不延长 Cookie。"""
    if not isinstance(state, dict) or scope not in _SCOPE_FIELDS:
        return ""
    if platform == "xhs":
        root = "xiaohongshu.com"
        strong = {"web_session"} if scope == "web" else _CREATOR_COOKIES
    elif platform == "shipinhao" and scope == "web":
        root = "weixin.qq.com"
        strong = {"sessionid", "_finder_auth"}
    else:
        return ""

    def allowed(host, *, cookie_name=""):
        host = str(host or "").lower().lstrip(".")
        if not (host == root or host.endswith("." + root)):
            return False
        if platform == "xhs":
            creator_host = host == "creator." + root or host.endswith(".creator." + root)
            if scope == "web":
                return not creator_host
            # 创作域可完整恢复；共享根域只携带明确的创作凭据，不复制主站态。
            return creator_host or (host == root and cookie_name in _CREATOR_COOKIES)
        return True

    raw_cookies = state.get("cookies", [])
    raw_origins = state.get("origins", [])
    if not isinstance(raw_cookies, list) or not isinstance(raw_origins, list):
        return ""
    cookies = []
    for cookie in raw_cookies:
        if not isinstance(cookie, dict) or not allowed(
                cookie.get("domain"), cookie_name=cookie.get("name", "")):
            continue
        if not cookie.get("name") or not cookie.get("value"):
            continue
        if platform == "xhs" and scope == "web" and cookie["name"] in _CREATOR_COOKIES:
            continue
        expires = cookie.get("expires", -1)
        if not isinstance(expires, (int, float)) or (expires >= 0 and expires <= time.time()):
            continue
        cookies.append(cookie)
    if not any(cookie["name"] in strong for cookie in cookies):
        return ""
    origins = [origin for origin in raw_origins
               if isinstance(origin, dict)
               and allowed(urlsplit(str(origin.get("origin", ""))).hostname)]
    return json.dumps({"cookies": cookies, "origins": origins}, ensure_ascii=False)


def persist_authenticated_state(identity, baseline: dict, *, scope: str,
                                authenticated_user_id: str, state: dict) -> bool:
    """原快照与账号身份同时匹配才原子更新，拒绝过期 context 回写。"""
    field = _SCOPE_FIELDS.get(scope)
    user_id = str(authenticated_user_id or "").strip()
    if (field is None or identity.account_id is None or not user_id
            or user_id != baseline.get("user_id")
            or baseline.get("account_id") != identity.account_id
            or baseline.get("platform") != identity.platform
            or baseline.get("browser_profile_dir") != identity.profile_dir
            or scope not in baseline.get("snapshots", {})):
        return False
    serialized = scoped_state(state, identity.platform, scope)
    if not serialized:
        return False
    values = {field: serialized}
    if identity.platform == "shipinhao":
        # 视频号读写共用同一认证域；本人验证后同步双列，避免读路径一直选旧态。
        values = {"storage_state": serialized, "creator_storage_state": serialized}
    # 两个 scope 都比较，任何新扫码保存都使旧 context 失去写入资格。
    with get_session() as session:
        result = session.execute(update(DouyinAccount).where(
            DouyinAccount.id == identity.account_id,
            DouyinAccount.platform == identity.platform,
            DouyinAccount.sec_uid == user_id,
            DouyinAccount.profile_dir == baseline["profile_dir"],
            DouyinAccount.storage_state == baseline["snapshots"].get("web", ""),
            DouyinAccount.creator_storage_state == baseline["snapshots"].get("creator", ""),
        ).values(values))
        session.commit()
        if result.rowcount != 1:
            return False
    baseline["snapshots"][scope] = serialized
    if identity.platform == "shipinhao":
        baseline["snapshots"].update(web=serialized, creator=serialized)
    identity.session_snapshots.update(baseline["snapshots"])
    identity.bridge_states = tuple(value for value in baseline["snapshots"].values() if value)
    return True
