"""抖音发布入口(浏览器自动化抖音创作者服务平台 creator.douyin.com)。

抖音 PC 端上传要分片传 upload 节点 + a_bogus 签名 + create_aweme,纯 HTTP 直发链路长、
易随改版失效;发布是低频写操作,和快手一样走浏览器自动化性价比最高,也贴合本项目
「登录态浏览器 + 免手写签名」的路线:用账号专属持久 profile(已含创作者登录态)打开
发布页,上传文件、填标题/正文、点发布。

⚠️ 实验性:发布页选择器随抖音改版可能失效,集中在下面的 _* 选择器常量;
   发布时弹真实窗口,遇滑块验证 / 需补封面 / 定位话题必填可在窗口里手动处理。

调试:失败(含「已点发布但未确认成功」)时会把截图 + 页面 URL/文本快照写到
   data/debug/dy_publish_*.{png,txt},并在服务端控制台打印 [dy-publish] 日志。
   抖音创作平台改版频繁,首次真机发布基本都要据此把选择器校准一次。
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlsplit
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

from ...browser.identity import Identity
from ...browser.manager import BrowserManager

UPLOAD_URL = "https://creator.douyin.com/creator-micro/content/upload"
# 图文发布入口(default-tab=3 直达「发布图文」;失败再退回点 tab)
IMAGE_URL = "https://creator.douyin.com/creator-micro/content/upload?default-tab=3"
_TAB_IMAGE = ['div:has-text("发布图文")', 'text=发布图文', 'text=图文']
# 视频有独立「标题」短标题输入;图文有「作品标题」
_TITLE_SEL = ['input[placeholder*="填写作品标题"]', 'input[placeholder*="作品标题"]',
              'input[placeholder*="标题"]', '.title-input input']
# 正文/简介富文本(抖音创作者用 editor-kit 富文本,contenteditable)
_DESC_SEL = ['.editor-kit-editor-container [contenteditable="true"]',
             'div[data-placeholder*="简介"]', 'div[data-placeholder*="作品"]',
             'div[contenteditable="true"]', '.zone-container',
             'textarea[placeholder*="简介"]', 'textarea']
# 最终提交按钮(排除「定时发布」等干扰,后面再按 enabled + 文本精确过滤)
_PUBLISH_BTN = ['button:has-text("发布")', 'button:has-text("发布作品")',
                'div[class*="content-confirm"] button', '.publish-btn button', '.button-publish']

_DEBUG_DIR = Path(__file__).resolve().parents[3] / "data" / "debug"


def _redact(value, limit=300) -> str:
    text = str(value)
    text = re.sub(r"https?://\S+", "[链接已隐藏]", text)
    text = re.sub(r"(?i)(token|cookie|authorization|sessionid|a_bogus|signature)\s*[:=]\s*[^\s,;]+",
                  r"\1=[已隐藏]", text)
    text = re.sub(r"\b1[3-9]\d{9}\b", "[手机号已隐藏]", text)
    return text[:limit]


class _SubmitDiagnostics:
    """仅采集点击后发起的同页写请求；未知接口只做诊断，不当成功契约。"""

    def __init__(self, page):
        self.page = page
        self.active = False
        self.requests = []
        self.tasks = set()
        self.records = []

    def request(self, request):
        if not self.active or request.method not in {"POST", "PUT", "PATCH"}:
            return
        try:
            target = urlsplit(request.url)
            current = urlsplit(self.page.url)
            if any(part in target.path.lower() for part in ("log", "report", "collect", "metrics", "monitor", "upload")):
                return
            if (target.scheme, target.netloc) == (current.scheme, current.netloc) and request.frame == self.page.main_frame:
                self.requests.append(request)
                self.requests = self.requests[-100:]
        except Exception:
            return

    def response(self, response):
        if not any(response.request is request for request in self.requests):
            return
        task = asyncio.create_task(self.capture(response))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def capture(self, response):
        record = {"path": urlsplit(response.url).path[:200], "http_status": response.status}
        try:
            payload = await response.json()
            if isinstance(payload, dict):
                for key in ("status_code", "status", "code", "message", "msg", "status_msg", "aweme_id", "item_id"):
                    value = payload.get(key)
                    if isinstance(value, (str, int, float, bool)):
                        record[key] = _redact(value)
                for key in ("data", "aweme"):
                    nested = payload.get(key)
                    if isinstance(nested, dict):
                        for field in ("aweme_id", "item_id", "status_code", "message", "msg"):
                            value = nested.get(field)
                            if isinstance(value, (str, int, float, bool)):
                                record[f"{key}.{field}"] = _redact(value)
        except Exception:
            record["body"] = "非 JSON 或响应体不可读"
        if len(self.records) < 40:
            self.records.append(record)
            _log("提交时段响应(非成功证据): " + json.dumps(record, ensure_ascii=False))

    async def flush(self):
        if self.tasks:
            done, pending = await asyncio.wait(tuple(self.tasks), timeout=3)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def save(self):
        _DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        path = _DEBUG_DIR / f"dy_publish_responses_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
        path.write_text(json.dumps(self.records, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)


async def _upload_in_progress(page) -> str:
    """缺少文案或读取异常只能得到 UNKNOWN，不能证明传输结束。"""
    try:
        text = await page.inner_text("body")
        if "作品上传中" in text or "上传完成后将自动发布" in text:
            return "UPLOADING"
    except Exception:
        pass
    return "UNKNOWN"


async def _validation_errors(page) -> str:
    """只读取可见表单错误/警报，避免把页面帮助说明当作失败。"""
    try:
        errors = page.locator('[role="alert"], .semi-form-field-error-message, .semi-toast-content')
        messages = []
        for index in range(await errors.count()):
            error = errors.nth(index)
            if await error.is_visible():
                text = (await error.inner_text()).strip()
                if text and any(word in text for word in ("失败", "不能为空", "请填写", "请上传", "请选择", "未完成", "不符合", "错误", "不支持", "超出")):
                    messages.append(_redact(text))
        return "；".join(dict.fromkeys(messages))[:800]
    except Exception:
        return ""

# 管理页跳转、成功文案和作品列表均不能证明本次投稿成功。
# 抖音风控人工验证(短信验证码 / 扫码 / 滑块):需用户在弹出窗口里手动完成,不能自动化
_VERIFY_KW = ("接收短信验证码", "短信验证码", "为确保是本人操作", "输入验证码",
              "安全验证", "完成验证", "拖动滑块", "使用原设备扫码", "身份验证")


def _log(msg: str) -> None:
    print(f"[dy-publish] {msg}", flush=True)


async def _visible_any(page, keywords) -> str:
    """返回第一个当前可见的关键词文案(无则空串);用于快速轮询,不阻塞等待。"""
    for kw in keywords:
        try:
            if await page.get_by_text(kw, exact=False).first.is_visible():
                return kw
        except Exception:
            continue
    return ""


async def _dump(page, tag: str) -> str:
    """把当前页面截图 + URL/可见文本快照落盘,返回截图路径(供日志/前端提示)。"""
    try:
        _DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = _DEBUG_DIR / f"dy_publish_{tag}_{stamp}"
        png = str(base.with_suffix(".png"))
        try:
            await page.screenshot(path=png, full_page=True)
        except Exception:
            png = ""
        try:
            txt = await page.inner_text("body")
        except Exception:
            txt = ""
        base.with_suffix(".txt").write_text(
            f"url: {urlsplit(page.url)._replace(query='', fragment='').geturl()}\n\n{_redact(txt, 4000)}", encoding="utf-8")
        _log(f"已存诊断快照 tag={tag} url={page.url} png={png}")
        return png
    except Exception as e:
        _log(f"存快照失败: {e!r}")
        return ""


async def _click_first(page, selectors, timeout=2500) -> bool:
    for sel in selectors:
        try:
            await page.click(sel, timeout=timeout)
            return True
        except Exception:
            continue
    return False


async def _fill_first(page, selectors, text, timeout=3000) -> bool:
    for sel in selectors:
        try:
            el = page.locator(sel).first
            await el.wait_for(state="visible", timeout=timeout)
            await el.click(timeout=timeout)
            try:
                await el.fill(text, timeout=timeout)
            except Exception:
                # contenteditable 富文本 fill 不一定支持,退回键入
                await page.keyboard.press("ControlOrMeta+A")
                await page.keyboard.type(text)
            actual = await el.evaluate("el => ('value' in el ? el.value : el.innerText) || ''")
            # 实际编辑器在每段尾插入 U+200B 光标占位符（2026-11-08
            # 真实快照）；只忽略该字符及换行编码，不删除用户标点或空白。
            normalize = lambda value: value.replace("\u200b", "").replace("\r\n", "\n").replace("\r", "\n")
            if normalize(actual) != normalize(text):
                continue
            _log(f"填入文本用选择器 {sel!r}")
            return True
        except Exception:
            continue
    return False


async def _wait_editor(page, timeout_ms: int) -> bool:
    """等编辑器可见；编辑页可能边编辑边上传，不能作为传输完成证据。"""
    for sel in _DESC_SEL:
        try:
            await page.locator(sel).first.wait_for(state="visible", timeout=timeout_ms)
            return True
        except Exception:
            continue
    return False


async def _primary_publish_button(page):
    """挑最终「发布」按钮:文本恰为发布/发布作品、可见、可用;取最后一个(表单底部)。"""
    try:
        btns = page.locator('button')
        n = await btns.count()
    except Exception:
        return None
    cand = None
    for i in range(n):
        b = btns.nth(i)
        try:
            if not await b.is_visible():
                continue
            t = ((await b.inner_text()) or "").strip()
            if t in ("发布", "发布作品", "发布视频", "发布图文"):
                cand = b   # 页面里可能多个,取靠后的(底部提交)
        except Exception:
            continue
    return cand


async def _dump_radios(page) -> None:
    """把页面上疑似单选项/可点标签的真实文案打出来,便于按实际文案校准。"""
    try:
        texts = await page.eval_on_selector_all(
            'label, [role="radio"], .semi-radio, .semi-radio-addon, [class*="radio"]',
            "els => els.map(e => (e.innerText||'').trim()).filter(t => t && t.length <= 12)")
        seen, out = set(), []
        for t in texts:
            if t not in seen:
                seen.add(t); out.append(t)
        _log(f"页面可选项文案候选: {out[:40]}")
    except Exception as e:
        _log(f"枚举单选项失败: {e!r}")


async def _choose_radio(page, label: str) -> bool:
    """点一个单选项。**只走安全精确策略**,绝不 force / 不点任意祖先 ——
    否则可能误点「继续添加/封面」等触发系统选图框的按钮,卡死自动化。"""
    # 1) 无障碍 role=radio(Semi 给单选组件挂 role),用 check() 语义最稳
    try:
        loc = page.get_by_role("radio", name=label, exact=True)
        if await loc.count():
            await loc.first.scroll_into_view_if_needed(timeout=2000)
            try:
                await loc.first.check(timeout=2500)
            except Exception:
                await loc.first.click(timeout=2500)
            _log(f"已选发布设置「{label}」(role)")
            return True
    except Exception:
        pass
    # 2) 仅在 Semi 单选组件内、且整项文本恰等于 label 的元素上点(不碰其它任何东西)
    try:
        radios = page.locator('label.semi-radio, .semi-radio, label[class*="radio"]')
        n = await radios.count()
        for i in range(n):
            r = radios.nth(i)
            try:
                txt = ((await r.inner_text()) or "").strip()
            except Exception:
                continue
            if txt == label:
                await r.scroll_into_view_if_needed(timeout=2000)
                await r.click(timeout=2000)
                _log(f"已选发布设置「{label}」(semi-radio)")
                return True
    except Exception:
        pass
    _log(f"⚠️ 未点中发布设置「{label}」(已安全跳过,不乱点)—— 打印页面实际可选项供校准:")
    await _dump_radios(page)
    return False


async def _apply_publish_settings(page, visibility: str, allow_save: bool) -> None:
    """设置「谁可以看」「保存权限」。公开 / 允许为抖音默认值,非默认才点,减少误点。"""
    vis_label = {"friends": "好友可见", "private": "仅自己可见"}.get(visibility, "")
    if vis_label:                       # public=默认,不动
        await _choose_radio(page, vis_label)
    if not allow_save:                  # 允许=默认,只在「不允许」时点
        await _choose_radio(page, "不允许")


async def _declaration_modal(page):
    """只识别已核对标题的声明弹层，不处理未知遮罩。"""
    boxes = page.locator(".semi-modal-content")
    for index in range(await boxes.count()):
        box = boxes.nth(index)
        if await box.is_visible():
            title = box.get_by_text("对作品内容添加声明", exact=True)
            if await title.count() and await title.first.is_visible():
                return box
    return None


async def _open_declaration(page):
    modal = await _declaration_modal(page)
    if modal is not None:
        return modal
    # 优先未选择入口；已保存文案只能用于重开核验，不能作为选中证据。
    for text in ("请选择自主声明", "内容由AI生成"):
        entries = page.get_by_text(text, exact=True)
        for index in range(await entries.count()):
            entry = entries.nth(index)
            if not await entry.is_visible() or await entry.evaluate(
                "el => !!el.closest('[role=dialog], [class*=modal], [class*=dialog], [class*=popup]')"
            ):
                continue
            for attempt in range(2):
                try:
                    await entry.scroll_into_view_if_needed(timeout=2000)
                    if attempt:
                        # 只重定位视口以避开固定底栏，不删除遮罩、不强制点击。
                        await entry.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
                        await page.wait_for_timeout(400)
                    await entry.click(timeout=3000)
                except Exception as exc:
                    _log(f"声明入口点击受阻 attempt={attempt + 1}: {exc!r}")
                for _ in range(6):
                    modal = await _declaration_modal(page)
                    if modal is not None:
                        return modal
                    await page.wait_for_timeout(200)
            # 已找到可见入口却受阻，保留现场，不改点其它可能无关的文本。
            return None
    return None


async def _declaration_option(modal):
    labels = modal.locator("label.semi-radio")
    for index in range(await labels.count()):
        label = labels.nth(index)
        if await label.is_visible() and (await label.inner_text()).strip() == "内容由AI生成":
            return label
    return None


async def _declaration_checked(label) -> bool:
    # 仅认原生 checked / ARIA / Semi 的完整选中类名，不认文本或 unchecked 子串。
    return bool(await label.evaluate("""el => {
        if (el.getAttribute('aria-checked') === 'true' || el.classList.contains('semi-radio-checked')) return true;
        return [...el.querySelectorAll('input[type=radio], [role=radio]')].some(
            item => item.checked === true || item.getAttribute('aria-checked') === 'true');
    }"""))


async def _save_declaration(modal) -> bool:
    buttons = modal.get_by_role("button", name="确定", exact=True)
    for index in range(await buttons.count()):
        button = buttons.nth(index)
        if await button.is_visible() and await button.is_enabled():
            await button.click(timeout=3000)
            await modal.wait_for(state="hidden", timeout=4000)
            return True
    return False


async def _apply_ai_declaration(page) -> bool:
    """先验证原生选中态，再保存，重新打开声明弹层读回持久化状态。"""
    stage = "open"

    async def fail(message):
        _log(f"抖音 AI 声明失败 stage={stage}: {message}")
        await _dump(page, f"declaration_{stage}")
        return False

    try:
        modal = await _open_declaration(page)
        if modal is None:
            return await fail("未找到已知声明弹层，入口可能被未知遮罩拦截")
        stage = "select"
        label = await _declaration_option(modal)
        if label is None:
            return await fail("弹层没有精确匹配的 AI 选项")
        if not await _declaration_checked(label):
            await label.click(timeout=3000)
        for _ in range(6):
            if await _declaration_checked(label):
                break
            await page.wait_for_timeout(200)
        else:
            return await fail("点击后没有原生选中证据，不保存")
        stage = "save"
        if not await _save_declaration(modal):
            return await fail("声明弹层没有可用的精确确定按钮")
        stage = "readback"
        modal = await _open_declaration(page)
        if modal is None:
            return await fail("保存后无法重新打开声明弹层核验")
        label = await _declaration_option(modal)
        if label is None or not await _declaration_checked(label):
            return await fail("保存后未读回原生选中态，文本出现不算成功")
        if not await _save_declaration(modal):
            return await fail("读回后无法关闭已知声明弹层")
        _log("抖音 AI 声明选中及保存后读回均已确认")
        return True
    except Exception as exc:
        return await fail(repr(exc))


async def publish_douyin(mgr: BrowserManager, identity: Identity,
                         storage_state_json: str, media_type: str, title: str,
                         desc: str, media_paths: List[str], topics: str = "",
                         visibility: str = "public", allow_save: bool = True,
                         headed: bool = True, timeout_seconds: int = 180,
                         ai_declaration: str = "none",
                         account_id: int | None = None,
                         task_id: int | None = None
                         ) -> Tuple[bool, str, str]:
    """发布一条抖音作品。返回 (ok, result_url, error)。
    storage_state_json 仅用于校验(实际登录态在该账号持久 profile 里)。
    visibility: public 公开 | friends 好友可见 | private 仅自己可见;allow_save: 是否允许他人保存。
    ai_declaration: ai_generated=必须确认原生声明；ai_best_effort=尽力设置，未确认警告后继续。"""
    declaration_policy = (ai_declaration or "none").strip().lower()
    want_decl = declaration_policy in {"ai_generated", "ai_best_effort"}
    required = declaration_policy == "ai_generated"
    files = [str(Path(p)) for p in media_paths if p and Path(p).exists()]
    if not files:
        return False, "", "没有可用的本地媒体文件(路径不存在)"
    tags = [t.strip().lstrip("#") for t in (topics or "").split(",") if t.strip()]
    # 抖音正文 = 简介 + 话题(话题写进正文,发布时自动识别 #)
    body = ((desc or "") + ("\n" + " ".join(f"#{t}" for t in tags) if tags else "")).strip()[:2000]

    if not (title or "").strip() and not body:
        return False, "", "发布内容为空：请填写标题或简介，未点击发布按钮。"

    try:
        ctx = await mgr.open_write_context(identity)
    except RuntimeError as exc:
        return False, "", str(exc)
    try:
        page = await ctx.new_page()
    except BaseException:
        mgr.release_pending_write(identity.key, ctx)
        await ctx.close()
        raise
    diagnostics = _SubmitDiagnostics(page)
    page.on("request", diagnostics.request)
    page.on("response", diagnostics.response)

    # 保险:媒体上传我们全用 set_input_files(不触发 filechooser),故任何 filechooser
    # 事件都是意外(比如误点了「继续添加/封面」的 <input type=file>),自动取消避免卡死。
    # 注:抖音部分选图用系统级 showOpenFilePicker,此 hook 拦不到 —— 根本对策是别乱点。
    def _fc_guard(fc):
        async def _cancel():
            try:
                await fc.set_files([])
            except Exception:
                pass
        asyncio.ensure_future(_cancel())
    try:
        page.on("filechooser", _fc_guard)
    except Exception:
        pass

    ok, result_url, error = False, "", ""
    submit_started = False
    upload_started = False
    decl_ok = True          # 未要求声明时视为满足
    try:
        url = IMAGE_URL if media_type == "images" else UPLOAD_URL
        _log(f"打开发布页 {url} (media_type={media_type}, files={len(files)})")
        await page.goto(url, wait_until="domcontentloaded", timeout=40000)
        await page.wait_for_timeout(3000)
        if "passport" in page.url or "/login" in page.url:
            await _dump(page, "loggedout")
            return False, "", "logged_out:抖音创作平台未登录,请先在账号页点「创作者登录」"
        if media_type == "images":
            await _click_first(page, _TAB_IMAGE, timeout=2000)
            await page.wait_for_timeout(1200)
        try:
            # 调用超时也可能已经触发上传，必须在交付文件前保护现场。
            upload_started = True
            await page.locator('input[type="file"]').first.set_input_files(
                files if media_type == "images" else files[:1], timeout=15000)
            _log("已提交文件,等待上传/转码…")
        except Exception as e:
            await _dump(page, "nofileinput")
            return False, "", f"上传文件失败(未找到文件输入框?): {e!r}"

        # 等表单编辑器出现(= 已跳到编辑页;视频转码慢,给足时间)
        edit_timeout = 120000 if media_type == "video" else 45000
        if not await _wait_editor(page, edit_timeout):
            await _dump(page, "noeditor")
            return False, "", ("上传后未进入编辑页(视频可能仍在转码或上传失败)。"
                               "请在弹出的窗口里查看,或到抖音创作平台重试。")
        _log(f"已进入编辑页 url={page.url}")
        await page.wait_for_timeout(1500)

        if (title or "").strip():
            if not await _fill_first(page, _TITLE_SEL, title.strip()[:30]):
                await _dump(page, "title_failed")
                return False, "", "标题填写或读回校验失败，已停止，未点击发布按钮。"
            await page.wait_for_timeout(400)
        if body:
            if not await _fill_first(page, _DESC_SEL, body):
                await _dump(page, "description_failed")
                return False, "", "简介填写或读回校验失败，已停止，未点击发布按钮。"
        await page.wait_for_timeout(800)

        # 发布设置:谁可以看 / 保存权限(公开、允许为默认,仅非默认才点)
        await _apply_publish_settings(page, visibility, allow_save)
        await page.wait_for_timeout(600)

        # AI 内容声明:抖音"自主声明"已前置到投稿页,勾「内容由 AI 生成」
        if want_decl:
            try:
                decl_ok = await _apply_ai_declaration(page)
            except Exception as exc:
                decl_ok = False
                _log(f"AI 声明操作异常: {exc!r}")
            if not decl_ok:
                if required:
                    return False, "", "未能确认「内容由 AI 生成」声明，已停止发布，未点击发布按钮。"
                error = "warn:未能确认抖音原生 AI 声明，已按尽力策略继续发布；请到平台核对并补标。"
                _log(error)
            await page.wait_for_timeout(500)

        # 轮询等「发布」按钮可用(视频未处理完时按钮 disabled),最多 ~90s
        validation = await _validation_errors(page)
        if validation:
            await _dump(page, "validation")
            return False, "", f"发布表单校验失败，未点击发布按钮：{validation}"
        btn = None
        enabled = False
        for _ in range(45):
            btn = await _primary_publish_button(page)
            if btn is not None:
                try:
                    if await btn.is_enabled():
                        enabled = True
                        break
                except Exception:
                    enabled = False
            await page.wait_for_timeout(2000)
        if btn is None:
            await _dump(page, "nobtn")
            return False, "", "未找到发布按钮(发布页可能改版)。已存诊断截图到 data/debug/。"
        if not enabled:
            validation = await _validation_errors(page)
            await _dump(page, "disabled")
            return False, "", f"发布按钮持续不可用，未点击发布按钮。{validation}"
        try:
            await btn.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        if not await btn.is_enabled():
            await _dump(page, "disabled")
            return False, "", "发布按钮已变为不可用，未点击发布按钮。"
        submit_started = True
        diagnostics.active = True
        # 某些抖音发布页版本会有悬浮组件(#micro / .micro-*) 盖在「发布」按钮上,
        # 导致 Playwright 判定元素被遮挡而点击超时。点击前先把覆盖层移出命中区(仅改 UI,不影响提交)。
        try:
            await page.evaluate(
                "() => {"
                "const kill = (el) => { if (!el) return; el.style.pointerEvents='none';"
                " el.style.visibility='hidden'; el.style.display='none'; };"
                "document.querySelectorAll('#micro').forEach(kill);"
                "document.querySelectorAll('[class*=\"micro-\"]').forEach(kill);"
                "}"
            )
        except Exception:
            pass
        try:
            try:
                await btn.click(timeout=5000)
            except Exception:
                # 仍被遮挡时,退化为对按钮元素派发一次原生点击(只点这一次,避免二次提交)。
                await btn.evaluate("el => el.click()")
            _log("已点击发布按钮")
        except Exception as exc:
            # 点击超时也可能已经写入，禁止通过其它选择器再次提交。
            await _dump(page, "click_uncertain")
            return False, "", f"write_uncertain:发布点击结果不确定，未重复提交。请先到作品管理核对后再决定是否重试。{exc!r}"

        # 提交后到「作品管理」按标题核对是否真的出现该作品(私密也算),命中即判定成功。
        try:
            _ctx = page.context
            _vp = await _ctx.new_page()
            try:
                await _vp.goto("https://creator.douyin.com/creator-micro/content/manage",
                               wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass
            _confirmed = False
            for _k in range(20):
                await _vp.wait_for_timeout(3000)
                try:
                    _body = await _vp.inner_text("body")
                except Exception:
                    _body = ""
                if title and title in _body:
                    _confirmed = True
                    break
            try:
                await _vp.close()
            except Exception:
                pass
            if _confirmed:
                _log("作品管理已核对到本次作品，判定发布成功")
                return True, "", ""
        except Exception as _e:
            _log(f"作品管理核对异常(忽略,继续人工验证等待): {_e!r}")

        # 尚无已核实的官方投稿 POST 响应及作品 ID 契约，不凭页面猜测成功。
        # 仍保留人工验证等待，避免提交后立即关闭需要用户操作的窗口。
        ok = False
        deadline = max(int(timeout_seconds), 300)   # 秒;留足人工验证时间
        waited, verify_notified = 0, False
        while waited < deadline:
            validation = await _validation_errors(page)
            if validation:
                await _dump(page, "validation_after_submit")
                return False, "", ("write_uncertain:点击发布后页面提示校验错误：" + validation
                                   + "。未确认写入，勿直接重复提交，请先核对作品管理。")
            # 管理页可能继续后台上传；UNKNOWN 也不能提前结束或释放保护。
            await _upload_in_progress(page)
            vkw = await _visible_any(page, _VERIFY_KW)
            if vkw and not verify_notified:
                verify_notified = True
                try:
                    from ...human_actions import push
                    push("verify", f"抖音发布需要人工验证：{vkw}。请在已打开窗口完成验证；已点击发布，勿重复投稿。",
                         account_id=account_id, platform="douyin", task_id=task_id,
                         source="publish", open_url=page.url)
                except Exception:
                    _log("人工介入提醒登记失败，仍保留当前验证窗口")
                await _dump(page, "verify")
                _log(f"⚠️ 抖音要求人工验证「{vkw}」—— 请在弹出的浏览器窗口里完成"
                     f"(输入短信验证码 / 扫码 / 滑块),完成后本流程会自动继续,最多等 {deadline}s")
            await page.wait_for_timeout(2000)
            waited += 2
        # 未取得与本次提交绑定的作品 ID，不返回管理页或旧卡片链接。
        result_url = ""
        if verify_notified:
            error = ("write_uncertain:发布后出现人工验证(短信验证码/扫码)，等待时间内未确认成功。"
                     "请先到作品管理核对，勿直接重复提交。")
        else:
            png = await _dump(page, "unconfirmed")
            error = ("write_uncertain:已点发布，但未取得本次投稿成功响应及作品 ID，不能证明已发布。"
                     "管理页跳转、成功文案及旧作品卡均不算本次成功证据。"
                     "请先人工核对作品管理与账号主页，勿直接重复提交。"
                     f"诊断截图：{png or 'data/debug/dy_publish_unconfirmed_*.png'}")
    except Exception as e:
        try:
            await _dump(page, "exception")
        except Exception:
            pass
        if submit_started:
            ok, result_url = False, ""
            error = f"write_uncertain:提交开始后发生异常，结果未确认，勿直接重复提交，请先核对作品管理。{e!r}"
        else:
            error = f"发布异常: {e!r}"
    finally:
        diagnostics.active = False
        try:
            await diagnostics.flush()
            if submit_started:
                _log(f"本次提交响应诊断：{diagnostics.save()}")
        except Exception as exc:
            _log(f"保存响应诊断失败: {exc!r}")
        try:
            page.remove_listener("request", diagnostics.request)
            page.remove_listener("response", diagnostics.response)
        except Exception:
            pass
        try:
            if upload_started or submit_started:
                state = await _upload_in_progress(page)
                _log(f"上传状态 {state}，保留账号窗口及保护；请人工核对，禁止自动再次投稿。")
            else:
                mgr.release_pending_write(identity.key, ctx)
                await ctx.close()
        except Exception:
            pass
    return ok, result_url, error
