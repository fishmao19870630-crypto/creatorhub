"""AI 生成内容声明（平台原生开关）——跨平台通用勾选。

依据《人工智能生成合成内容标识办法》（2025-09-01 施行）与各平台规范，用 AI 生成
或 AI 合成（配音/画面/文案）的作品应在发布时主动声明。**平台只认发布页里的原生
开关**，在正文里写一句"本文由 AI 生成"平台后台不识别，因此这里一律点原生控件。

各平台入口与文案（2026-11 核对）：

| 平台 | 入口 | 选项文案 |
|---|---|---|
| 抖音 | 投稿页「自主声明」/「高级设置」 | 内容由 AI 生成 |
| 小红书 | 「笔记内容声明」 | 笔记含 AI 合成内容 |
| 快手 | 「内容声明」 | 含有 AI 生成内容 |
| 视频号 | 「内容声明」/「更多设置」 | 内容由 AI 生成 |
| B站 | 更多设置→声明与权益→创作声明（biliup 走 creation_statement 字段） | 含 AI 生成内容 |

页面改版频繁，这里按「入口文案 → 选项文案 → 读回选中态」三级降级，任何一步失败
都返回 False 交给调用方决定（不静默假装已标注）。
"""
from __future__ import annotations

from typing import Callable, Sequence

# 入口（点击后才出现选项）：按优先级排列，先精确后宽松
ENTRY_TEXT: dict[str, tuple[str, ...]] = {
    "douyin": ("自主声明", "发文助手自主声明", "内容声明", "作品声明", "高级设置"),
    "xhs": ("笔记内容声明", "内容类型声明", "内容声明", "更多设置"),
    "kuaishou": ("内容声明", "作品声明", "高级设置"),
    "shipinhao": ("内容声明", "更多设置", "声明原创"),
}

# 选项（要勾上的那个）：越靠前越精确
OPTION_TEXT: dict[str, tuple[str, ...]] = {
    "douyin": ("内容由AI生成", "内容由 AI 生成", "内容由人工智能生成"),
    "xhs": ("笔记含AI合成内容", "笔记含 AI 合成内容", "含AI合成内容", "含 AI 合成内容"),
    "kuaishou": ("含有AI生成内容", "含有 AI 生成内容", "内容由AI生成", "内容由 AI 生成"),
    "shipinhao": ("内容由AI生成", "内容由 AI 生成", "含AI生成内容", "含 AI 生成内容"),
}

# 判断"已选中"的 class / 属性片段
_CHECKED_HINT = ("checked", "active", "selected", "is-on", "semi-switch-checked")

_MAX_LABEL_LEN = 24      # 只点短文案，避免点到整段说明文字


def _log_default(msg: str) -> None:
    print(f"[ai-declare] {msg}", flush=True)


async def _visible(el) -> bool:
    try:
        return await el.is_visible()
    except Exception:
        return False


async def _text_of(el) -> str:
    try:
        return ((await el.inner_text()) or "").strip()
    except Exception:
        return ""


async def _click_entry(page, text: str) -> bool:
    """点开声明入口。只认短文案的可点元素，避免点到说明段落。"""
    # 1) 优先 button / role=button / label（真正可点的控件）
    for sel in ('button', '[role="button"]', 'label', 'li', 'div[class*="cell"]',
                'div[class*="item"]'):
        try:
            loc = page.locator(sel).filter(has_text=text)
            n = await loc.count()
            for i in range(min(n, 6)):
                el = loc.nth(i)
                if not await _visible(el):
                    continue
                t = await _text_of(el)
                if not t or len(t) > 40:
                    continue
                await el.scroll_into_view_if_needed(timeout=1500)
                await el.click(timeout=2500)
                _log_default(f"已展开入口「{text}」")
                return True
        except Exception:
            continue
    # 2) 兜底：文本节点本身
    try:
        el = page.get_by_text(text, exact=True).first
        if await _visible(el):
            await el.scroll_into_view_if_needed(timeout=1500)
            await el.click(timeout=2500)
            _log_default(f"已展开入口「{text}」(text)")
            return True
    except Exception:
        pass
    return False


_OPTION_SELECTOR = ('label, [role="radio"], [role="checkbox"], '
                    'div[class*="option"], div[class*="item"], li, span')


async def _selected(el) -> bool:
    """只认控件本身或其子控件的明确选中证据，不把文本出现当作成功。"""
    try:
        if await el.is_checked(timeout=1000):
            return True
    except Exception:
        pass
    try:
        if (await el.get_attribute("aria-checked") or "").lower() == "true":
            return True
        classes = (await el.get_attribute("class") or "").lower().split()
        if any(token in _CHECKED_HINT or token in {
            "semi-radio-checked", "semi-checkbox-checked", "ant-radio-checked",
            "ant-checkbox-checked", "is-checked", "is-selected",
        } for token in classes):
            return True
        controls = el.locator('input[type="radio"], input[type="checkbox"], '
                              '[role="radio"], [role="checkbox"]')
        for i in range(await controls.count()):
            control = controls.nth(i)
            try:
                if await control.is_checked(timeout=1000):
                    return True
            except Exception:
                pass
            if (await control.get_attribute("aria-checked") or "").lower() == "true":
                return True
    except Exception:
        pass
    return False


async def _pick_option(page, labels: Sequence[str]) -> bool:
    """在已展开的面板里点中 AI 声明选项，并尝试读回选中态。"""
    for label in labels:
        # a) 单选/复选语义控件
        for role in ("radio", "checkbox"):
            try:
                loc = page.get_by_role(role, name=label, exact=True)
                for i in range(await loc.count()):
                    el = loc.nth(i)
                    if await _visible(el):
                        if await _selected(el):
                            return True
                        try:
                            await el.check(timeout=2500)
                        except Exception:
                            if not await _selected(el):
                                await el.click(timeout=2500)
                        _log_default(f"已尝试选择声明「{label}」({role})")
                        return True
            except Exception:
                pass
        # b) 文本精确匹配 → 点到最近的 label/div 上
        for sel in ('label', 'div[class*="option"]', 'div[class*="item"]',
                    'li', 'span'):
            try:
                loc = page.locator(sel).filter(has_text=label)
                n = await loc.count()
                for i in range(min(n, 6)):
                    el = loc.nth(i)
                    if not await _visible(el):
                        continue
                    t = await _text_of(el)
                    if (not t or len(t) > _MAX_LABEL_LEN
                            or "".join(t.split()) != "".join(label.split())):
                        continue
                    if await _selected(el):
                        return True
                    await el.scroll_into_view_if_needed(timeout=1500)
                    await el.click(timeout=2500)
                    _log_default(f"已尝试选择声明「{label}」({sel})")
                    return True
            except Exception:
                continue
    return False


async def _is_selected(page, labels: Sequence[str]) -> bool:
    """读回：选项所在元素是否带选中态标记（拿不准就当未选中）。"""
    for label in labels:
        try:
            for role in ("radio", "checkbox"):
                loc = page.get_by_role(role, name=label, exact=True)
                for i in range(await loc.count()):
                    el = loc.nth(i)
                    if await _visible(el) and await _selected(el):
                        return True
            loc = page.locator(_OPTION_SELECTOR).filter(has_text=label)
            for i in range(await loc.count()):
                el = loc.nth(i)
                if not await _visible(el):
                    continue
                text = await _text_of(el)
                if (text and len(text) <= _MAX_LABEL_LEN
                        and "".join(text.split()) == "".join(label.split())
                        and await _selected(el)):
                    return True
        except Exception:
            pass
    return False


async def _has_declaration_option(box, labels: Sequence[str] | None = None) -> bool:
    """弹层必须包含可见、精确匹配的 AI 选项，隐藏模板或说明文字不算。"""
    labels = labels if labels is not None else tuple(
        label for options in OPTION_TEXT.values() for label in options)
    for label in labels:
        for role in ("radio", "checkbox"):
            controls = box.get_by_role(role, name=label, exact=True)
            for i in range(await controls.count()):
                if await _visible(controls.nth(i)):
                    return True
        options = box.locator(_OPTION_SELECTOR).filter(has_text=label)
        for i in range(await options.count()):
            option = options.nth(i)
            if (await _visible(option)
                    and "".join((await _text_of(option)).split()) == "".join(label.split())):
                return True
    return False


async def _click_confirm(root, labels: Sequence[str] | None = None) -> bool:
    """在可见的弹层里点「确定/确认/完成」。

    很多平台（抖音实测如此）选了声明后必须再点确定才生效，只点选项不保存。
    限定在 modal/dialog 容器内点，避免误触页面主按钮（例如提交按钮）。
    """
    for sel in ('[class*="modal"]', '[class*="dialog"]', '[class*="popup"]',
                '[role="dialog"]', '[class*="drawer"]'):
        try:
            boxes = root.locator(sel)
            n = await boxes.count()
            for i in range(min(n, 4)):
                box = boxes.nth(i)
                if not await _visible(box) or not await _has_declaration_option(box, labels):
                    continue
                for txt in ("确定", "确认", "完成", "保存"):
                    btn = box.locator('button, [role="button"]').filter(has_text=txt)
                    if await btn.count():
                        b = btn.last
                        if await _visible(b) and await _text_of(b) == txt:
                            await b.click(timeout=2500)
                            _log_default(f"已点弹层「{txt}」")
                            return True
        except Exception:
            continue
    return False


def _roots(page) -> list:
    """主页面 + 所有子 frame。视频号/部分后台上传页把表单放在 iframe 里。"""
    roots = []
    try:
        roots.append(page)
    except Exception:
        pass
    try:
        for fr in page.frames:
            try:
                if fr != page.main_frame:
                    roots.append(fr)
            except Exception:
                continue
    except Exception:
        pass
    return roots


async def _has_open_panel(root, labels: Sequence[str] | None = None) -> bool:
    panels = root.locator('[class*="modal"], [class*="dialog"], [class*="popup"], '
                          '[role="dialog"], [class*="drawer"]')
    for i in range(await panels.count()):
        panel = panels.nth(i)
        if await _visible(panel) and await _has_declaration_option(panel, labels):
            return True
    return False


async def _verify_and_save(page, root, labels, entries, log, settle_ms) -> bool:
    await page.wait_for_timeout(settle_ms)
    if not await _is_selected(root, labels):
        log("阶段=selected_readback：未读到明确选中证据，停止发布")
        return False
    log("阶段=selected_readback：已读到选中证据")
    had_panel = await _has_open_panel(root, labels)
    confirmed = await _click_confirm(root, labels)
    await page.wait_for_timeout(settle_ms)
    if not confirmed:
        if had_panel:
            log("阶段=confirm：声明弹层未找到可用确认按钮，停止发布")
            return False
        selected = await _is_selected(root, labels)
        log("阶段=persisted_readback：内联控件选中态已确认" if selected else
            "阶段=persisted_readback：内联选中态消失，停止发布")
        return selected
    if await _has_open_panel(root, labels):
        log("阶段=confirm：点击确认后弹层仍可见，停止发布")
        return False
    log("阶段=confirm：已确认且弹层关闭，开始持久化读回")
    # 关闭弹层会隐藏选项；重开只读，不重新选择，避免把未保存状态补选成成功。
    for candidate in _roots(page):
        for entry in entries:
            if not await _click_entry(candidate, entry):
                continue
            await page.wait_for_timeout(settle_ms)
            for reopened in _roots(page):
                if await _is_selected(reopened, labels):
                    if not await _click_confirm(reopened, labels):
                        log("阶段=persisted_readback：已读回但无法关闭确认面板，停止发布")
                        return False
                    await page.wait_for_timeout(settle_ms)
                    if await _has_open_panel(reopened, labels):
                        log("阶段=persisted_readback：读回后确认面板未关闭，停止发布")
                        return False
                    log("阶段=persisted_readback：重开后选中态已确认")
                    return True
            log("阶段=persisted_readback：重开后无选中证据，停止发布")
            return False
    log("阶段=persisted_readback：无法重开声明入口核验，停止发布")
    return False


async def apply_ai_declaration(page, platform: str, *,
                               logger: Callable[[str], None] | None = None,
                               settle_ms: int = 700) -> bool:
    """勾选平台原生「AI 生成内容」声明。返回 True=确认已选，False=没勾上。

    调用方在 False 时应把情况告诉用户，不要当成"已标注"继续。
    会在主页面与所有 iframe 里依次查找（视频号表单在 micro/content iframe 内）。
    """
    log = logger or _log_default
    pf = (platform or "").strip().lower()
    labels = OPTION_TEXT.get(pf, ())
    if not labels:
        log(f"平台 {pf} 无 AI 声明映射，跳过")
        return False

    roots = _roots(page)
    entries = ENTRY_TEXT.get(pf, ())
    log(f"阶段=locate：平台={pf}，搜索根数={len(roots)}")
    # 已选中也必须经过确认流程，避免把尚未保存的弹层状态当成成功。
    for root in roots:
        if await _is_selected(root, labels) or await _pick_option(root, labels):
            return await _verify_and_save(page, root, labels, entries, log, settle_ms)

    for root in roots:
        for entry in entries:
            if not await _click_entry(root, entry):
                continue
            log(f"阶段=entry：已展开「{entry}」")
            await page.wait_for_timeout(settle_ms)
            for r2 in _roots(page):
                if await _is_selected(r2, labels) or await _pick_option(r2, labels):
                    return await _verify_and_save(page, r2, labels, entries, log, settle_ms)

    log(f"阶段=locate：未找到「{labels[0]}」选项（页面可能改版），停止发布")
    return False
