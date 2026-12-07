#!/usr/bin/env python
"""CreatorHub MCP Server —— 让 AI 直接操作自媒体发布工作台。

协议: MCP (stdio)。运行前需先启动 CreatorHub 本体:
    .venv/Scripts/python.exe creatorhub.py --skip-install

默认连 http://127.0.0.1:8000,可用环境变量 CREATORHUB_URL 覆盖。

工具分组:
  账号/登录  list_accounts / start_qr_login / poll_qr_login / open_account_browser
  发布       upload_media / create_publish_task / publish_video / run_publish_task
             get_publish_task / list_publish_tasks / delete_publish_task
  人工介入   list_human_actions / request_human_verification / resolve_human_action

设计原则:
  - 所有工具返回 JSON 字符串,失败也返回 {"ok": false, "error": ...},不抛异常给模型。
  - 发布是长任务(视频上传/转码可达数分钟),publish_video 默认「建任务 + 后台触发」
    后立刻返回,由 AI 用 get_publish_task 轮询,避免 MCP 调用超时。
  - 遇到平台验证(滑块/短信/扫码)无法自动化时,用 request_human_verification:
    登记一条待处理 + 弹出可见浏览器,人过完验证再继续。
"""
from __future__ import annotations

import json
import mimetypes
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

BASE = (os.environ.get("CREATORHUB_URL") or "http://127.0.0.1:8000").rstrip("/")
TIMEOUT = float(os.environ.get("CREATORHUB_TIMEOUT") or 30)
PLATFORMS = ("douyin", "xhs", "kuaishou", "shipinhao", "bilibili")
PF_NAME = {"douyin": "抖音", "xhs": "小红书", "kuaishou": "快手",
           "shipinhao": "视频号", "bilibili": "B站"}

mcp = FastMCP(
    "creatorhub",
    instructions="""CreatorHub 是本地自媒体发布工作台(默认 http://127.0.0.1:8000)。
平台取值:douyin(抖音) / xhs(小红书) / kuaishou(快手) / shipinhao(视频号) / bilibili(B站)。

标准流程:
1. health 确认服务在线 → list_accounts(platform) 拿到 account_id 与 can_publish。
2. 内容没准备好时,先把标题/正文/话题草稿给用户看,等用户确认。
3. upload_media(本地绝对路径) → create_publish_task 或直接用 publish_video。
4. publish_video 是异步的:返回后立刻用 get_publish_task(task_id, wait_seconds=60) 轮询,
   视频上传+转码通常 1~5 分钟,不要重复触发同一个任务。

硬规则:
- 任何会真正发出去的操作(create_publish_task 不填时间、publish_video、run_publish_task),
  执行前必须让用户确认「发哪个平台哪个账号 / 标题 / 正文 / 话题 / 时间」。用户没明确说"发",
  只做草稿和检查,不要调用发布工具。
- 定时发布优先用 delay_minutes(相对分钟,服务端现算);用户给的是明确钟点且你确定日期时
  才用 scheduled_at(ISO 带 +08:00 偏移)。不要自己拼接日期字符串里缺时区的时间。
- 平台字数限制:B站 标题 ≤80 字,小红书/抖音/快手 ≤20 字。超了先压缩再提交。
- AI 内容优先使用平台原生声明。ai_declaration="ai_generated" 是严格策略：
  声明无法确认就停止，不能自行降级。用户明确同意「找不到或无法确认声明也继续发布」时，
  显式传 ai_declaration="ai_best_effort"：尽力设置并确认原生声明，未确认则继续并返回 warn。
  B站尽力策略因声明映射未核实，不传猜测的声明 ID，返回原生声明未添加的 warn。
  ai_best_effort 本轮仅支持抖音/小红书/B站/视频号，快手不支持该新策略。
  不要用正文中的一句话冒充原生声明；确实不需要声明时才传 "none"。
  error 以 "warn:" 开头时必须原样转告用户；声明可能未添加或未确认，不能声称已声明，
  应提示到平台核对并补标。
- 遇到滑块/短信/人脸/扫码等人工验证:调 request_human_verification(account_id, reason,
  open_browser=True),然后告诉用户在浏览器窗口完成验证,完成后再继续;不要反复重试发布。
- 账号 manual_review_required 为 true 时,先让用户处理,不要继续投递。
- 失败时工具返回 {"ok": false, "error": ...},把 error 原文和下一步建议一起告诉用户,
  不要静默重试。
""",
)


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


async def _call(method: str, path: str, *, params=None, body=None,
                files=None, data=None, timeout: float | None = None) -> dict:
    """统一请求封装:永远返回 dict,不抛异常。"""
    try:
        async with httpx.AsyncClient(timeout=timeout or TIMEOUT) as c:
            r = await c.request(method, f"{BASE}{path}", params=params,
                                json=body, files=files, data=data)
    except httpx.HTTPError as exc:
        return {"ok": False,
                "error": f"连不上 CreatorHub({BASE}): {exc.__class__.__name__}",
                "hint": "先在 E:/IdeaProjects/creatorhub 运行 "
                        "`.venv/Scripts/python.exe creatorhub.py --skip-install`"}
    if r.status_code >= 400:
        detail = ""
        try:
            payload = r.json()
            detail = payload.get("detail") if isinstance(payload, dict) else payload
        except Exception:  # noqa: BLE001
            detail = r.text[:400]
        return {"ok": False, "status_code": r.status_code, "error": str(detail)[:600]}
    try:
        return {"ok": True, "data": r.json()}
    except Exception:  # noqa: BLE001
        return {"ok": True, "data": r.text[:2000]}


def _save_data_url(data_url: str, tag: str) -> str:
    """把 data:image/png;base64,... 落成临时文件,返回路径(便于用户直接打开扫码)。"""
    if not data_url.startswith("data:"):
        return ""
    try:
        import base64
        import tempfile
        head, b64 = data_url.split(",", 1)
        ext = ".png" if "png" in head else ".jpg"
        path = Path(tempfile.gettempdir()) / f"creatorhub_qr_{tag}{ext}"
        path.write_bytes(base64.b64decode(b64))
        return str(path)
    except Exception:  # noqa: BLE001
        return ""


def _task_view(t: dict) -> dict:
    """发布任务裁剪成 AI 需要看的字段。"""
    return {
        "id": t.get("id"),
        "platform": t.get("platform"),
        "platform_name": PF_NAME.get(t.get("platform", ""), t.get("platform")),
        "account_id": t.get("account_id"),
        "title": t.get("title"),
        "media_type": t.get("media_type"),
        "media_count": t.get("media_count"),
        "ai_declaration": t.get("ai_declaration") or "none",
        "status": t.get("status"),
        "error": (t.get("error") or "")[:300],
        "result_url": t.get("result_url") or "",
        "scheduled_at": t.get("scheduled_at"),
        "next_allowed_at": t.get("next_allowed_at"),
    }


HUMAN_WORDS = ("验证", "captcha", "verification", "短信", "扫码", "登录态",
               "verifycenter", "风控", "人机")


def _needs_human(task: dict, accounts: list[dict]) -> dict | None:
    """判断这次发布是否卡在「必须人来过验证」。返回人工介入提示或 None。"""
    acc_id = task.get("account_id")
    acc = next((a for a in accounts if a.get("id") == acc_id), None)
    reason = ""
    if acc and (acc.get("manual_review_required")
                or acc.get("status") == "verification_required"):
        reason = acc.get("manual_review_reason") or "账号需要人工完成平台验证"
    elif task.get("status") == "uncertain":
        reason = "发布结果待确认(可能已提交、也可能被平台拦下)"
    elif any(w in (task.get("error") or "") for w in HUMAN_WORDS):
        reason = task.get("error") or "平台要求人工验证"
    if not reason:
        return None
    return {"needs_human": True, "reason": reason[:300],
            "account_id": acc_id,
            "how_to": "让用户在工作台点「打开浏览器处理」过验证,或把窗口弹给用户;"
                      "处理完调用 resolve_human_action 收尾",
            "dashboard_url": f"{BASE}/#publish"}


async def _accounts(platform: str = "") -> list[dict]:
    r = await _call("GET", "/api/accounts", params={"platform": platform} if platform else None)
    return r.get("data") or [] if r.get("ok") else []


async def _find_task(task_id: int) -> dict | None:
    r = await _call("GET", "/api/publish")
    if not r.get("ok"):
        return None
    for t in r.get("data") or []:
        if t.get("id") == task_id:
            return t
    return None


# ─────────────────────────── 系统 / 账号 ───────────────────────────


@mcp.tool()
async def health() -> str:
    """检查 CreatorHub 是否在线。所有发布操作前建议先调一次。"""
    r = await _call("GET", "/health", timeout=8)
    if not r.get("ok"):
        return _j(r)
    accs = await _accounts()
    pending = await _call("GET", "/api/human-actions", params={"status": "pending"})
    return _j({"ok": True, "base_url": BASE, "accounts": len(accs),
               "pending_human_actions": len(pending.get("data") or [])})


@mcp.tool()
async def list_accounts(platform: str = "") -> str:
    """列出已登录的账号。

    Args:
        platform: 可选,douyin / xhs / kuaishou / shipinhao / bilibili;留空返回全部。
    """
    if platform and platform not in PLATFORMS:
        return _j({"ok": False, "error": f"platform 只能是 {list(PLATFORMS)}"})
    r = await _call("GET", "/api/accounts", params={"platform": platform} if platform else None)
    if not r.get("ok"):
        return _j(r)
    rows = [{
        "id": a.get("id"),
        "platform": a.get("platform"),
        "platform_name": PF_NAME.get(a.get("platform", ""), a.get("platform")),
        "nickname": a.get("nickname"),
        "uid": a.get("sec_uid") or a.get("douyin_id"),
        "status": a.get("status"),
        "can_publish": bool(a.get("has_creator") or a.get("has_storage")
                            or a.get("platform") in ("bilibili", "douyin",
                                                     "kuaishou", "shipinhao")),
        "manual_review_required": bool(a.get("manual_review_required")),
        "manual_review_reason": a.get("manual_review_reason") or "",
        "write_pause_reason": a.get("write_pause_reason") or "",
    } for a in (r.get("data") or [])]
    return _j({"ok": True, "count": len(rows), "accounts": rows})


# ─────────────────────────── 登录 ───────────────────────────


@mcp.tool()
async def start_qr_login(platform: str = "bilibili", proxy: str = "") -> str:
    """发起扫码登录并返回二维码。

    目前只有 B站 支持通过本工具扫码(返回 task_id + 二维码图片文件路径,
    让用户用手机 B站 App 扫码),然后用 poll_qr_login 查结果。
    其他平台请在浏览器里手动扫码:用 open_account_browser 打开登录页。

    Args:
        platform: bilibili(目前仅支持)
        proxy: 可选,给这次登录走代理
    """
    if platform != "bilibili":
        return _j({"ok": False,
                   "error": f"{PF_NAME.get(platform, platform)}不支持 MCP 扫码,请用 open_account_browser 打开登录页人工扫码",
                   "hint": f"先调用 list_accounts('{platform}') 看是否已有可用账号"})
    r = await _call("POST", "/api/login/bilibili/qr/start", params={"proxy": proxy} if proxy else None)
    if not r.get("ok"):
        return _j(r)
    d = r.get("data") or {}
    qr_path = _save_data_url(d.get("image") or "", d.get("task_id") or "qr")
    return _j({"ok": True, "task_id": d.get("task_id"),
               "qr_image_path": qr_path,
               "expires_in": d.get("expires_in"),
               "instruction": "把二维码图片给用户扫(手机 B站 App),扫完调用 poll_qr_login"})


@mcp.tool()
async def poll_qr_login(task_id: str) -> str:
    """查询扫码登录结果。返回 waiting / scanned / confirmed / expired。

    Args:
        task_id: start_qr_login 返回的 task_id
    """
    r = await _call("GET", "/api/login/bilibili/qr/poll", params={"task_id": task_id})
    if not r.get("ok"):
        return _j(r)
    d = r.get("data") or {}
    state = d.get("status") or d.get("state") or ""
    out = {"ok": True, "status": state, "raw": {k: v for k, v in d.items() if k != "qr_png"}}
    if state in ("confirmed", "success", "done"):
        out["message"] = "登录成功,账号已入库,可以开始发布"
    elif state == "expired":
        out["message"] = "二维码已过期,重新调用 start_qr_login"
    else:
        out["message"] = "还没确认,稍等 2 秒再查一次"
    return _j(out)


@mcp.tool()
async def open_account_browser(account_id: int, url: str = "") -> str:
    """用该账号的登录态弹出一个真实浏览器窗口(有头),给人手动操作。

    典型用途:平台要求滑块/短信/扫码验证、需要人工确认发布结果。

    Args:
        account_id: 账号 id(见 list_accounts)
        url: 可选,停在该地址(仅允许本平台域名)
    """
    params = {"url": url} if url else None
    r = await _call("POST", f"/api/accounts/{account_id}/open-browser", params=params,
                    timeout=90)
    if not r.get("ok"):
        return _j(r)
    return _j({"ok": True, "message": "浏览器窗口已弹出,请让用户在该窗口中完成验证",
               "account_id": account_id, "detail": r.get("data")})


# ─────────────────────────── 发布 ───────────────────────────


@mcp.tool()
async def upload_media(paths: list[str]) -> str:
    """把本地文件上传到 CreatorHub,返回可供发任务使用的 media_paths。

    Args:
        paths: 本地绝对路径列表(图集多图 / 视频单文件)
    """
    if not paths:
        return _j({"ok": False, "error": "paths 不能为空"})
    missing = [p for p in paths if not Path(p).is_file()]
    if missing:
        return _j({"ok": False, "error": "以下文件不存在", "paths": missing})
    files = []
    for p in paths:
        f = Path(p)
        mime = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        files.append(("files", (f.name, f.read_bytes(), mime)))
    r = await _call("POST", "/api/publish/upload", files=files, timeout=600)
    if not r.get("ok"):
        return _j(r)
    saved = (r.get("data") or {}).get("files") or []
    return _j({"ok": True, "media_paths": [s.get("path") for s in saved],
               "files": saved})


def _resolve_schedule(scheduled_at: str, delay_minutes: int) -> str:
    """把「多久以后」换算成本机时区的 ISO 时间。

    优先用显式 scheduled_at;否则用 delay_minutes 现算。
    让模型用相对分钟数,避免它自己算日期/时区算错。
    """
    if scheduled_at:
        return scheduled_at
    if delay_minutes and int(delay_minutes) > 0:
        when = datetime.now().astimezone() + timedelta(minutes=int(delay_minutes))
        return when.isoformat(timespec="seconds")
    return ""


@mcp.tool()
async def create_publish_task(account_id: int, title: str = "", desc: str = "",
                              media_type: str = "video", media_paths: list[str] | None = None,
                              topics: str = "", scheduled_at: str = "",
                              delay_minutes: int = 0,
                              ai_declaration: str = "none",
                              location: str = "", visibility: str = "public",
                              allow_save: bool = True) -> str:
    """创建一个发布任务(加入队列),不立即执行。

    ⚠️ 注意:既不填 scheduled_at 也不填 delay_minutes = 立刻排入待发队列,
    引擎每 15 秒扫一次,最迟约 15 秒后就会真的发布。只想准备素材时不要调用本工具。

    定时发布:优先用 delay_minutes(相对分钟数,服务端现算,不会算错时区);
    只有用户给的是明确日期时间且需要精确到某个钟点时,才用 scheduled_at。

    Args:
        account_id: 账号 id(先用 list_accounts 查)
        title: 标题(B站 上限 80 字,其他平台 20 字)
        desc: 正文
        media_type: video 或 images
        media_paths: upload_media 返回的路径列表
        topics: 话题,逗号分隔,不带 #
        scheduled_at: ISO 时间(带时区),如 2026-11-07T09:00:00+08:00;留空=尽快
        delay_minutes: 多少分钟后发布;0=不延后。与 scheduled_at 二选一
        ai_declaration: "ai_generated"=必须确认平台原生 AI 声明，否则停止；
            "ai_best_effort"=尽力设置，找不到或未确认仍继续，成功时保留 warn，不能声称已声明；
            B站尽力模式不发送未核实声明 ID，并提示原生声明未添加。"none"=不声明
        location: 位置(仅视频号)
        visibility: public / friends / private(仅抖音)
        allow_save: 是否允许他人保存(仅抖音)
    """
    if not media_paths:
        return _j({"ok": False, "error": "media_paths 不能为空,先调用 upload_media"})
    body = {
        "account_id": account_id, "media_type": media_type, "title": title,
        "desc": desc, "topics": topics, "media_paths": list(media_paths),
        "location": location, "visibility": visibility, "allow_save": allow_save,
        "ai_declaration": ai_declaration or "none",
    }
    when = _resolve_schedule(scheduled_at, delay_minutes)
    if when:
        body["scheduled_at"] = when
    r = await _call("POST", "/api/publish", body=body)
    if not r.get("ok"):
        return _j(r)
    t = r.get("data") or {}
    return _j({"ok": True, "task": _task_view(t),
               "next_step": "调用 run_publish_task 立即发布,或等引擎自动排队"})


@mcp.tool()
async def publish_video(account_id: int, video_path: str, title: str,
                        desc: str = "", topics: str = "", scheduled_at: str = "",
                        delay_minutes: int = 0, ai_declaration: str = "ai_generated",
                        trigger_now: bool = True) -> str:
    """一步完成:上传单个视频并建发布任务(B站/抖音/快手/视频号)。

    Args:
        account_id: 账号 id(先用 list_accounts 查)
        video_path: 本地视频文件绝对路径
        title: 标题(B站 ≤80 字,其他平台 ≤20 字)
        desc: 简介
        topics: 逗号分隔话题,不带 #
        scheduled_at: ISO 时间(带时区);留空=尽快
        delay_minutes: 多少分钟后发布,0=不延后;定时优先用这个
        ai_declaration: 默认 "ai_generated"——必须确认原生 AI 声明，否则停止。
            用户同意未确认也继续时传 "ai_best_effort"；尽力设置，未确认以 warn 明示，不冒称已声明。
            AI 生成画面/AI 配音/脚本由 AI 写的内容都应当声明(依《人工智能生成合成
            内容标识办法》及抖音/小红书/B站/快手平台规范)。确实不是 AI 内容时传 "none"。
        trigger_now: True=建完立刻在后台执行;False=只入队
    """
    up = await upload_media([video_path])
    up_payload = json.loads(up)
    if not up_payload.get("ok"):
        return up
    paths = up_payload.get("media_paths") or []
    created = await create_publish_task(account_id, title=title, desc=desc,
                                        media_type="video", media_paths=paths,
                                        topics=topics, scheduled_at=scheduled_at,
                                        delay_minutes=delay_minutes,
                                        ai_declaration=ai_declaration)
    payload = json.loads(created)
    if not payload.get("ok"):
        return created
    task = payload.get("task") or {}
    tid = task.get("id")
    if trigger_now and tid:
        tr = await _call("POST", f"/api/publish/{tid}/trigger")
        payload["triggered"] = bool(tr.get("ok"))
        if not tr.get("ok"):
            payload["trigger_error"] = tr.get("error")
            payload["trigger_hint"] = "可改用 run_publish_task 重试"
        payload["next_step"] = ("已后台执行,用 get_publish_task 轮询;"
                                "视频上传+转码通常 1~5 分钟")
    return _j(payload)


@mcp.tool()
async def run_publish_task(task_id: int, wait_seconds: int = 0) -> str:
    """立即执行一个已存在的发布任务(异步触发)。

    Args:
        task_id: 发布任务 id
        wait_seconds: 0=触发后立即返回;>0=最多等这么多秒再看结果(上限 300)
    """
    r = await _call("POST", f"/api/publish/{task_id}/trigger")
    if not r.get("ok"):
        return _j(r)
    if wait_seconds <= 0:
        return _j({"ok": True, "task_id": task_id, "status": "triggered",
                   "next_step": "用 get_publish_task 轮询结果"})
    return await _wait_task(task_id, min(int(wait_seconds), 300))


async def _wait_task(task_id: int, seconds: int) -> str:
    import asyncio
    waited = 0
    task = None
    while waited < seconds:
        await asyncio.sleep(3)
        waited += 3
        task = await _find_task(task_id)
        if task and task.get("status") in ("done", "failed", "uncertain", "canceled"):
            break
    accs = await _accounts()
    out = {"ok": True, "task": _task_view(task or {"id": task_id}),
           "waited_seconds": waited}
    if task:
        human = _needs_human(task, accs)
        if human:
            out["human_action"] = human
    return _j(out)


@mcp.tool()
async def get_publish_task(task_id: int, wait_seconds: int = 0) -> str:
    """查询单个发布任务状态。终态:done / failed / uncertain / canceled。

    Args:
        task_id: 发布任务 id
        wait_seconds: >0 时最多等这么多秒直到进入终态(上限 300)
    """
    if wait_seconds > 0:
        return await _wait_task(task_id, min(int(wait_seconds), 300))
    task = await _find_task(task_id)
    if not task:
        return _j({"ok": False, "error": f"任务 {task_id} 不存在"})
    accs = await _accounts()
    out = {"ok": True, "task": _task_view(task)}
    human = _needs_human(task, accs)
    if human:
        out["human_action"] = human
    return _j(out)


@mcp.tool()
async def list_publish_tasks(platform: str = "", status: str = "", limit: int = 20) -> str:
    """列出发布任务(按 id 倒序)。

    Args:
        platform: 可选平台过滤
        status: 可选状态过滤:pending / publishing / done / failed / uncertain / draft / canceled
        limit: 最多返回条数,默认 20
    """
    params = {}
    if platform:
        params["platform"] = platform
    r = await _call("GET", "/api/publish", params=params or None)
    if not r.get("ok"):
        return _j(r)
    rows = [t for t in (r.get("data") or [])
            if not status or t.get("status") == status][:max(1, min(int(limit), 100))]
    return _j({"ok": True, "count": len(rows),
               "tasks": [_task_view(t) for t in rows]})


@mcp.tool()
async def delete_publish_task(task_id: int) -> str:
    """删除发布任务(执行中或结果待确认的任务不允许删除)。

    Args:
        task_id: 发布任务 id
    """
    r = await _call("DELETE", f"/api/publish/{task_id}")
    return _j(r if not r.get("ok") else {"ok": True, "deleted": task_id})


# ─────────────────────────── 人工介入 ───────────────────────────


@mcp.tool()
async def list_human_actions(status: str = "pending") -> str:
    """列出需要人工处理的项(平台验证、登录过期、结果待确认)。

    Args:
        status: pending / resolved / all
    """
    r = await _call("GET", "/api/human-actions", params={"status": status})
    if not r.get("ok"):
        return _j(r)
    rows = r.get("data") or []
    return _j({"ok": True, "count": len(rows), "actions": rows})


@mcp.tool()
async def request_human_verification(account_id: int, reason: str,
                                     kind: str = "verify",
                                     open_browser: bool = True,
                                     platform: str = "") -> str:
    """请人来完成平台验证(滑块/短信/扫码)。会登记一条待处理并在工作台弹提示框;
    open_browser=True 时还会弹出可见浏览器窗口让人直接操作。

    调用后应停止自动重试,等用户处理完再继续。

    Args:
        account_id: 需要验证的账号 id
        reason: 给用户看的原因,例如「发布时要求滑块验证」
        kind: verify / login / captcha / other
        open_browser: 是否同时弹出可见浏览器窗口
        platform: 可选,留空按账号自动推断
    """
    body = {"kind": kind, "reason": reason, "account_id": account_id,
            "platform": platform, "source": "mcp"}
    r = await _call("POST", "/api/human-actions", body=body)
    if not r.get("ok"):
        return _j(r)
    action = r.get("data") or {}
    opened = None
    if open_browser:
        ob = await _call("POST", f"/api/accounts/{account_id}/open-browser", timeout=90)
        opened = bool(ob.get("ok"))
        if not ob.get("ok"):
            action["open_browser_error"] = ob.get("error")
    return _j({"ok": True, "action": action, "browser_opened": opened,
               "needs_human": True,
               "instruction": "请用户在工作台弹框或刚打开的浏览器窗口里完成验证,"
                              "完成后调用 resolve_human_action 关闭提示",
               "dashboard_url": f"{BASE}/"})


@mcp.tool()
async def resolve_human_action(action_id: str = "", account_id: int = 0,
                               note: str = "") -> str:
    """标记人工处理已完成。传 action_id 关单条;传 account_id 关该账号全部待处理项。

    Args:
        action_id: 待处理项 id(见 list_human_actions)
        account_id: 或按账号批量关闭
        note: 备注,写进审计
    """
    if account_id:
        r = await _call("POST", f"/api/human-actions/resolve-account/{account_id}")
        return _j(r if not r.get("ok") else {"ok": True, "resolved": r["data"].get("resolved")})
    if not action_id:
        return _j({"ok": False, "error": "需要 action_id 或 account_id"})
    r = await _call("POST", f"/api/human-actions/{action_id}/resolve",
                    params={"note": note} if note else None)
    return _j(r if not r.get("ok") else {"ok": True, "action": r.get("data")})


def main() -> None:
    print(f"[creatorhub-mcp] base={BASE}", file=sys.stderr)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
