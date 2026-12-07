"""B站（哔哩哔哩）平台适配。

与项目内其他平台（Playwright 浏览器自动化）不同，B站：
- **登录**走官方 passport 二维码接口（扫码即出 Cookie，不弹浏览器）；
- **发布**依赖外部 `biliup` 可执行文件 + biliup cookie JSON；
- **评论监控/回复**走 Web API（WBI 签名），因此同样不占用浏览器。

对外导出：
- start_qr / poll_qr            扫码登录（申请二维码、轮询状态）
- publish_bilibili(...)         异步发布（biliup CLI）
- BiliClient                    评论读取与回复的 API 客户端
- bilibili_storage_state(...)   biliup cookie JSON -> Playwright storage_state
"""
from .publish import publish_bilibili
from .login import bilibili_storage_state, parse_biliup_cookie
from .qrlogin import (
    BilibiliLoginError,
    build_biliup_cookie,
    cookies_dict,
    poll_qr,
    qr_png_data_url,
    start_qr,
)
from .api import BiliApiError, BiliClient, parse_comment, parse_target_id

__all__ = [
    "publish_bilibili",
    "bilibili_storage_state",
    "parse_biliup_cookie",
    "BilibiliLoginError",
    "start_qr",
    "poll_qr",
    "build_biliup_cookie",
    "cookies_dict",
    "qr_png_data_url",
    "BiliApiError",
    "BiliClient",
    "parse_comment",
    "parse_target_id",
]
