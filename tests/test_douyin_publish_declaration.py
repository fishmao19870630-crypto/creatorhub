"""抖音声明离线回归：不创建浏览器、不上传、不发布。"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app.platforms.douyin import publish


@pytest.fixture(autouse=True)
def offline_submit(monkeypatch):
    monkeypatch.setattr(publish._SubmitDiagnostics, "save", lambda self: "mock-responses.json")
    monkeypatch.setattr(publish, "_fill_first", AsyncMock(return_value=True))


class Items:
    def __init__(self, items):
        self.items = items

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    @property
    def first(self):
        return self.items[0]


class Element:
    def __init__(self, page, kind, visible=True):
        self.page, self.kind, self.visible = page, kind, visible
        self.clicks = 0

    async def is_visible(self):
        return self.visible

    async def is_enabled(self):
        return True

    async def inner_text(self):
        return "内容由AI生成"

    async def scroll_into_view_if_needed(self, **kwargs):
        pass

    async def evaluate(self, script):
        if "closest" in script:
            return False
        if "scrollIntoView" in script:
            self.page.centered += 1
            return None
        assert "item.checked === true" in script
        return self.page.checked

    async def click(self, **kwargs):
        assert "force" not in kwargs
        self.clicks += 1
        if self.kind == "trigger":
            self.page.trigger_clicks += 1
            if self.page.blocked or (self.page.needs_center and not self.page.centered):
                raise TimeoutError("section.confirmWrapper-H2tMI7 intercepts pointer events")
            self.page.opened = True
            self.page.checked = self.page.persisted
        elif self.kind == "label":
            self.page.checked = self.page.selection_works
        elif self.kind == "confirm":
            self.page.confirms += 1
            if self.page.save_works:
                self.page.persisted = self.page.checked
            if self.page.closes:
                self.page.opened = False
        else:
            raise AssertionError("禁止点击未知元素")


class Modal(Element):
    async def is_visible(self):
        return self.page.opened

    def get_by_text(self, text, **kwargs):
        assert text == "对作品内容添加声明" and kwargs == {"exact": True}
        return Items([Element(self.page, "title")]) if self.page.known else Items([])

    def locator(self, selector):
        assert selector == "label.semi-radio"
        return Items([Element(self.page, "label")])

    def get_by_role(self, role, **kwargs):
        assert role == "button" and kwargs == {"name": "确定", "exact": True}
        return Items([Element(self.page, "confirm")]) if self.page.has_confirm else Items([])

    async def wait_for(self, **kwargs):
        assert kwargs["state"] == "hidden"
        if self.page.opened:
            raise TimeoutError("声明弹层未关闭")


class Page:
    def __init__(self, **kwargs):
        self.opened = False
        self.known = True
        self.checked = self.persisted = False
        self.blocked = self.needs_center = False
        self.selection_works = self.save_works = self.closes = self.has_confirm = True
        self.centered = self.trigger_clicks = self.confirms = 0
        self.hidden = Element(self, "trigger", visible=False)
        self.__dict__.update(kwargs)

    def locator(self, selector):
        assert selector == ".semi-modal-content"
        return Items([Modal(self, "modal")])

    def get_by_text(self, text, **kwargs):
        assert kwargs == {"exact": True}
        if text == "请选择自主声明":
            return Items([] if self.persisted else [self.hidden, Element(self, "trigger")])
        assert text == "内容由AI生成"
        return Items([Element(self, "trigger")]) if self.persisted else Items([])

    async def wait_for_timeout(self, milliseconds):
        pass


@pytest.fixture
def diagnostic(monkeypatch):
    dump = AsyncMock(return_value="fixture.png")
    monkeypatch.setattr(publish, "_dump", dump)
    return dump


@pytest.mark.parametrize("state", [{}, {"opened": True}, {"persisted": True}, {"needs_center": True}])
def test_declaration_verified_and_saved(state, diagnostic):
    page = Page(**state)
    assert asyncio.run(publish._apply_ai_declaration(page)) is True
    assert page.persisted and not page.opened
    assert page.confirms == 2
    assert page.hidden.clicks == 0
    assert page.trigger_clicks == (1 if state.get("opened") else 3 if state.get("needs_center") else 2)
    diagnostic.assert_not_awaited()


@pytest.mark.parametrize("state,stage", [
    ({"blocked": True}, "open"),
    ({"opened": True, "known": False, "blocked": True}, "open"),
    ({"selection_works": False}, "select"),
    ({"save_works": False}, "readback"),
    ({"closes": False}, "save"),
    ({"has_confirm": False}, "save"),
])
def test_declaration_failure_stops_and_dumps(state, stage, diagnostic):
    page = Page(**state)
    assert asyncio.run(publish._apply_ai_declaration(page)) is False
    diagnostic.assert_awaited_once_with(page, f"declaration_{stage}")
    if stage in {"open", "select"}:
        assert page.confirms == 0


def test_template_text_without_checked_state_cannot_pass(diagnostic):
    page = Page(selection_works=False)
    assert asyncio.run(publish._apply_ai_declaration(page)) is False
    assert page.confirms == 0
    diagnostic.assert_awaited_once_with(page, "declaration_select")


def test_failed_declaration_never_reaches_publish(monkeypatch):
    from types import SimpleNamespace

    file_input = SimpleNamespace(set_input_files=AsyncMock())
    page = SimpleNamespace(
        url=publish.UPLOAD_URL,
        goto=AsyncMock(),
        wait_for_timeout=AsyncMock(),
        on=lambda *args: None,
        locator=lambda selector: SimpleNamespace(first=file_input),
    )
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    manager = SimpleNamespace(open_write_context=AsyncMock(return_value=context))
    monkeypatch.setattr(publish, "_wait_editor", AsyncMock(return_value=True))
    monkeypatch.setattr(publish, "_apply_publish_settings", AsyncMock())
    monkeypatch.setattr(publish, "_apply_ai_declaration", AsyncMock(return_value=False))
    button_lookup = AsyncMock(side_effect=AssertionError("不允许进入发布阶段"))
    monkeypatch.setattr(publish, "_primary_publish_button", button_lookup)
    result = asyncio.run(publish.publish_douyin(
        manager, None, "{}", "video", "测试标题", "", [__file__], ai_declaration="ai_generated",
    ))
    assert result[0] is False and "未点击发布按钮" in result[2]
    button_lookup.assert_not_awaited()
    context.close.assert_not_awaited()


@pytest.mark.parametrize("mode", ["click_timeout", "read_error", "no_success", "verify", "manage_success", "text_success"])
@pytest.mark.parametrize("policy,decl_ok", [
    ("none", True), ("ai_best_effort", True), ("ai_best_effort", False),
])
def test_final_submit_boundary(monkeypatch, diagnostic, mode, policy, decl_ok):
    from types import SimpleNamespace

    file_input = SimpleNamespace(set_input_files=AsyncMock())
    page = SimpleNamespace(
        url=publish.UPLOAD_URL, goto=AsyncMock(), wait_for_timeout=AsyncMock(),
        on=lambda *args: None, locator=lambda selector: SimpleNamespace(first=file_input),
    )

    async def click(**kwargs):
        if mode == "click_timeout":
            raise TimeoutError("模拟响应超时，可能已提交")
        if mode == "manage_success":
            page.url = "https://creator.douyin.com/creator-micro/content/manage"

    button = SimpleNamespace(
        is_enabled=AsyncMock(return_value=True), scroll_into_view_if_needed=AsyncMock(),
        click=AsyncMock(side_effect=click),
    )
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    manager = SimpleNamespace(open_write_context=AsyncMock(return_value=context))
    monkeypatch.setattr(publish, "_wait_editor", AsyncMock(return_value=True))
    monkeypatch.setattr(publish, "_apply_publish_settings", AsyncMock())
    monkeypatch.setattr(publish, "_primary_publish_button", AsyncMock(return_value=button))
    declaration = AsyncMock(return_value=decl_ok)
    monkeypatch.setattr(publish, "_apply_ai_declaration", declaration)
    fallback = AsyncMock(side_effect=AssertionError("最终提交禁止二次点击"))
    monkeypatch.setattr(publish, "_click_first", fallback)

    async def visible(page, keywords):
        if mode == "read_error":
            raise RuntimeError("提交后页面读取异常")
        if mode == "text_success" and keywords != publish._VERIFY_KW:
            return "发布成功"
        if mode == "verify" and keywords == publish._VERIFY_KW:
            return "安全验证"
        return ""

    monkeypatch.setattr(publish, "_visible_any", visible)
    result = asyncio.run(publish.publish_douyin(
        manager, None, "{}", "video", "测试标题", "", [__file__], ai_declaration=policy))
    assert result[1] == ""
    if policy == "none":
        declaration.assert_not_awaited()
    else:
        declaration.assert_awaited_once_with(page)
    assert result[0] is False and result[2].startswith("write_uncertain:")
    button.click.assert_awaited_once()
    fallback.assert_not_awaited()
    context.close.assert_not_awaited()
