"""人工介入队列(文件持久化)。

用途:AI / MCP 通过 CreatorHub 发布或登录时,平台可能要求滑块、短信、扫码等
只能由人完成的验证。这类步骤无法自动化,流程会把一条「待人工处理」写进本队列,
工作台前端轮询到后弹出提示框,用户点「打开浏览器处理」在真实窗口里过验证,
处理完点「我已处理完」把记录置为 resolved,任务再继续。

设计取舍:不写数据库表(避免 SQLModel 迁移),用一个小 JSON 文件 + 进程内锁;
条目上限 50 条,超出丢弃最旧的已解决记录。多进程不安全,但 CreatorHub 是单进程
Uvicorn,够用。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

_LOCK = threading.Lock()
_MAX_KEEP = 50
_STORE: Path | None = None


def _store_path() -> Path:
    global _STORE
    if _STORE is None:
        from .config import load_config
        base = Path(load_config().db_path).parent
        base.mkdir(parents=True, exist_ok=True)
        _STORE = base / "human_actions.json"
    return _STORE


def _read() -> list[dict]:
    p = _store_path()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8") or "[]")
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _write(rows: list[dict]) -> None:
    p = _store_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows[-_MAX_KEEP:], ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(p)


def push(kind: str, reason: str, *, account_id: int | None = None,
         platform: str = "", task_id: int | None = None,
         source: str = "mcp", open_url: str = "") -> dict:
    """登记一条待人工处理的请求,返回该记录。kind: verify / login / captcha / other"""
    row = {
        "id": uuid.uuid4().hex[:12],
        "kind": (kind or "other")[:24],
        "reason": (reason or "")[:500],
        "account_id": account_id,
        "platform": platform,
        "task_id": task_id,
        "source": source[:24],
        "open_url": open_url,
        "status": "pending",
        "created_at": time.time(),
        "resolved_at": None,
    }
    with _LOCK:
        rows = _read()
        existing = next((r for r in rows if r.get("status") == "pending"
                         and r.get("kind") == row["kind"]
                         and r.get("account_id") == account_id
                         and r.get("platform") == platform
                         and r.get("task_id") == task_id
                         and r.get("source") == row["source"]
                         and r.get("reason") == row["reason"]), None)
        if existing:
            row = existing
        else:
            rows.append(row)
            _write(rows)
    # 文件锁外调度；队列业务键保证重复检测不会重复投递。
    from .notification_events import schedule_event
    schedule_event(f"human:{row['id']}", "需要人工处理", row["reason"],
                   category="human", platform=platform, account_id=account_id)
    return row


def list_rows(status: str = "pending") -> list[dict]:
    with _LOCK:
        rows = _read()
    if status and status != "all":
        rows = [r for r in rows if r.get("status") == status]
    return sorted(rows, key=lambda r: r.get("created_at") or 0, reverse=True)


def resolve(action_id: str, *, note: str = "") -> dict | None:
    with _LOCK:
        rows = _read()
        hit = None
        for r in rows:
            if r.get("id") == action_id:
                r["status"] = "resolved"
                r["resolved_at"] = time.time()
                if note:
                    r["note"] = note[:300]
                hit = r
                break
        if hit:
            _write(rows)
    return hit


def resolve_by_account(account_id: int) -> int:
    """用户处理完某个账号的验证后,把该账号所有待处理项一次性关掉。"""
    n = 0
    with _LOCK:
        rows = _read()
        for r in rows:
            if r.get("status") == "pending" and r.get("account_id") == account_id:
                r["status"] = "resolved"
                r["resolved_at"] = time.time()
                r["note"] = r.get("note") or "账号验证已处理"
                n += 1
        if n:
            _write(rows)
    return n
