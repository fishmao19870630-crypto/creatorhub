"""B站视频发布：通过 biliup CLI 执行。

与项目内其他平台走 Playwright 不同，B站复用 biliup 的成熟上传能力：
    biliup -u <cookie.json> upload <video> --title T --desc D --tid 21 --copyright 1 --tag a,b

一次任务只发 1 个视频（与 B站投稿页一致）。
"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path

from .runtime import run_biliup_command
from .qrlogin import BilibiliLoginError, ensure_biliup_credentials

_VIDEO_SUFFIXES = {".mp4", ".flv", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts", ".m2ts"}
_BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
_TITLE_MAX = 80


def _normalize_cookie_payload(text: str) -> dict:
    try:
        payload = json.loads(text or "")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"B站 cookie 不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("B站 cookie 不是 JSON 对象")
    if isinstance(payload.get("cookie_info"), dict) or isinstance(payload.get("cookies"), list):
        return payload
    raise ValueError("B站 cookie 缺少 cookies 列表")


def _pick_video(files: list[str]) -> Path:
    videos = [Path(f) for f in files if Path(f).is_file()]
    if not videos:
        raise ValueError("没有可用的视频文件")
    video = videos[0]
    if video.suffix.lower() not in _VIDEO_SUFFIXES:
        raise ValueError(f"B站仅支持视频文件，收到：{video.suffix or '(无扩展名)'}")
    return video


def _build_tags(topics: str) -> str:
    return ",".join(t.strip().lstrip("#") for t in (topics or "").split(",") if t.strip())


async def publish_bilibili(
    cookie_text: str,
    title: str,
    desc: str,
    files: list[str],
    topics: str = "",
    tid: int = 21,
    copyright_type: int = 1,
    ai_declaration: str = "none",
) -> tuple[bool, str, str]:
    """发布一个视频到 B站。返回 (ok, url, error)。

    ai_declaration="ai_generated" 时通过 biliup 的 --extra-fields 向投稿接口追加
    ``creation_statement: {"id": 1}``（B站「创作声明 → 含AI生成内容」）。
    严格策略保留现有 Web 投稿参数，失败不降级重试。
    ai_best_effort 因映射尚未核实，不发送上述声明 ID；投稿成功时返回未添加声明的 warn。
    """
    try:
        video = _pick_video(files)
        payload = await ensure_biliup_credentials(_normalize_cookie_payload(cookie_text))
    except (ValueError, BilibiliLoginError) as exc:
        return False, "", str(exc)

    clean_title = (title or video.stem or "B站投稿").strip()[:_TITLE_MAX]
    clean_desc = (desc or clean_title).strip()
    tags = _build_tags(topics)
    declaration_policy = (ai_declaration or "none").strip().lower()
    want_decl = declaration_policy in {"ai_generated", "ai_best_effort"}
    required = declaration_policy == "ai_generated"
    declaration_warning = (
        "warn:B站原生 AI 声明未添加：声明接口映射未核实，未传 creation_statement id=1；"
        "已按尽力策略投稿，请到平台核对并补标。"
        if want_decl and not required else ""
    )

    with tempfile.TemporaryDirectory(prefix="creatorhub-bili-") as td:
        cookie_path = Path(td) / "bilibili_cookie.json"
        cookie_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        base_args = [
            "-u", str(cookie_path),
            "upload", str(video),
            "--title", clean_title,
            "--desc", clean_desc,
            "--tid", str(int(tid or 21)),
            "--copyright", str(int(copyright_type or 1)),
        ]
        if tags:
            base_args.extend(["--tag", tags])

        decl_args = list(base_args)
        if required:
            decl_args.extend([
                "--submit", "web",
                "--extra-fields",
                json.dumps({"creation_statement": {"id": 1}},
                           ensure_ascii=False, separators=(",", ":")),
            ])

        async def _run(args: list[str]):
            try:
                return await asyncio.to_thread(run_biliup_command, args), ""
            except Exception as exc:  # noqa: BLE001  biliup 缺失/下载失败等
                return None, f"调用 biliup 失败：{exc}"

        result, launch_err = await _run(decl_args)
        if launch_err:
            return False, "", launch_err

        # 旧版 biliup 不支持声明参数时必须停止，不能去掉声明后重试投稿。
        if required and result.returncode != 0:
            blob = ((result.stderr or "") + (result.stdout or "")).lower()
            unsupported = any(k in blob for k in (
                "unexpected argument", "unrecognized", "unknown argument",
                "found argument", "invalid value"))
            if unsupported:
                return False, "", ("当前 biliup 不支持 AI 创作声明参数，已停止投稿，"
                                   "未去掉声明重试；请升级 biliup 后重试。")

        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        combined = "\n".join(x for x in (stdout, stderr) if x)

        if result.returncode != 0:
            detail = stderr or stdout or f"biliup 退出码 {result.returncode}"
            return False, "", detail[:800]

        match = _BV_RE.search(combined)
        url = f"https://www.bilibili.com/video/{match.group(0)}" if match else ""
        return True, url, declaration_warning
