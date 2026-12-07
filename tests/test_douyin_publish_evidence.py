"""投稿成功证据离线回归：只用 mock，不访问平台或数据库。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.platforms.douyin import publish


@pytest.mark.parametrize("text,expected", [
    ("作品上传中，请勿关闭页面\n上传完成后将自动发布\n5%", "UPLOADING"),
    ("内容管理 没有更多作品", "UNKNOWN"),
])
def test_management_upload_is_not_finished(text, expected):
    page = SimpleNamespace(inner_text=AsyncMock(return_value=text))
    assert asyncio.run(publish._upload_in_progress(page)) == expected


@pytest.fixture(autouse=True)
def offline_submit(monkeypatch):
    monkeypatch.setattr(publish._SubmitDiagnostics, "save", lambda self: "mock-responses.json")


@pytest.mark.parametrize("signal", [
    "manage_empty", "old_card", "same_title_old_card", "success_toast",
    "published_text", "reviewing_text", "old_card_with_id",
])
def test_page_signals_never_prove_current_submission(monkeypatch, signal):
    file_input = SimpleNamespace(set_input_files=AsyncMock())
    visible_texts = {
        "old_card": {"旧作品", "已发布"},
        "same_title_old_card": {"本次标题", "已发布"},
        "success_toast": {"发布成功"},
        "published_text": {"已发布"},
        "reviewing_text": {"审核中"},
        "old_card_with_id": {"本次标题", "已发布", "1234567890123456789"},
    }.get(signal, set())

    def get_by_text(text, **kwargs):
        return SimpleNamespace(first=SimpleNamespace(
            is_visible=AsyncMock(return_value=text in visible_texts)))

    page = SimpleNamespace(
        url=publish.UPLOAD_URL, on=Mock(), goto=AsyncMock(),
        wait_for_timeout=AsyncMock(), get_by_text=Mock(side_effect=get_by_text),
        locator=Mock(return_value=SimpleNamespace(first=file_input)),
        eval_on_selector_all=AsyncMock(return_value=[{
            "title": "本次标题", "aweme_id": "1234567890123456789",
            "href": "/video/1234567890123456789",
        }]),
    )

    async def click(**kwargs):
        if signal in {"manage_empty", "old_card", "same_title_old_card", "old_card_with_id"}:
            page.url = "https://creator.douyin.com/creator-micro/content/manage"

    button = SimpleNamespace(
        click=AsyncMock(side_effect=click), is_enabled=AsyncMock(return_value=True),
        scroll_into_view_if_needed=AsyncMock(),
    )
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    manager = SimpleNamespace(open_write_context=AsyncMock(return_value=context))
    monkeypatch.setattr(publish, "_wait_editor", AsyncMock(return_value=True))
    monkeypatch.setattr(publish, "_fill_first", AsyncMock(return_value=True))
    monkeypatch.setattr(publish, "_apply_publish_settings", AsyncMock())
    monkeypatch.setattr(publish, "_primary_publish_button", AsyncMock(return_value=button))
    dump = AsyncMock(return_value="mock-unconfirmed.png")
    monkeypatch.setattr(publish, "_dump", dump)

    result = asyncio.run(publish.publish_douyin(
        manager, None, "{}", "video", "本次标题", "", [__file__],
    ))

    assert result[0] is False
    assert result[1] == ""
    assert result[2].startswith("write_uncertain:")
    assert "不能证明已发布" in result[2]
    button.click.assert_awaited_once()
    context.close.assert_not_awaited()
    dump.assert_awaited_once_with(page, "unconfirmed")
    assert all(call.args[0] in publish._VERIFY_KW for call in page.get_by_text.call_args_list)


@pytest.mark.parametrize("failure", ["title", "description", "disabled", "validation", "after_submit"])
def test_preflight_failure_never_clicks(monkeypatch, failure):
    page = SimpleNamespace(
        url=publish.UPLOAD_URL, on=Mock(), goto=AsyncMock(), wait_for_timeout=AsyncMock(),
        locator=Mock(return_value=SimpleNamespace(first=SimpleNamespace(set_input_files=AsyncMock()))),
    )
    button = SimpleNamespace(is_enabled=AsyncMock(return_value=failure != "disabled"), click=AsyncMock(),
                             scroll_into_view_if_needed=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    manager = SimpleNamespace(open_write_context=AsyncMock(return_value=context))
    monkeypatch.setattr(publish, "_wait_editor", AsyncMock(return_value=True))
    monkeypatch.setattr(publish, "_fill_first", AsyncMock(side_effect=[failure != "title", failure != "description"]))
    monkeypatch.setattr(publish, "_apply_publish_settings", AsyncMock())
    validation = AsyncMock(return_value="请上传封面" if failure == "validation" else "")
    if failure == "after_submit":
        validation.side_effect = ["", "请上传封面"]
    monkeypatch.setattr(publish, "_validation_errors", validation)
    monkeypatch.setattr(publish, "_primary_publish_button", AsyncMock(return_value=button))
    monkeypatch.setattr(publish, "_dump", AsyncMock())
    result = asyncio.run(publish.publish_douyin(manager, None, "{}", "video", "标题", "正文", [__file__]))
    assert result[0] is False
    if failure == "after_submit":
        assert "请上传封面" in result[2] and result[2].startswith("write_uncertain:")
        button.click.assert_awaited_once()
    else:
        assert "未点击发布按钮" in result[2]
        button.click.assert_not_awaited()
    context.close.assert_not_awaited()


def test_empty_content_does_not_open_browser():
    manager = SimpleNamespace(open_headed=AsyncMock())
    result = asyncio.run(publish.publish_douyin(manager, None, "{}", "video", " ", " ", [__file__]))
    assert "内容为空" in result[2]
    manager.open_headed.assert_not_awaited()


def test_response_diagnostics_correlates_request_and_redacts():
    async def scenario():
        frame = object()
        page = SimpleNamespace(main_frame=frame, url=publish.UPLOAD_URL)
        diagnostic = publish._SubmitDiagnostics(page)
        request = SimpleNamespace(method="POST", url="https://creator.douyin.com/observed?token=secret", frame=frame)
        diagnostic.request(request)
        diagnostic.active = True
        diagnostic.response(SimpleNamespace(request=request))
        assert not diagnostic.tasks
        diagnostic.request(request)
        response = SimpleNamespace(request=request, url=request.url, status=200, json=AsyncMock(return_value={
            "status_code": 4, "message": "失败 token=secret 13812345678", "data": {"aweme_id": "123"},
            "cookie": "must-not-store", "user": {"phone": "must-not-store"},
        }))
        diagnostic.response(response)
        await diagnostic.flush()
        assert len(diagnostic.records) == 1
        record = diagnostic.records[0]
        assert record["path"] == "/observed"
        assert record["data.aweme_id"] == "123"
        assert record["status_code"] == "4"
        assert "secret" not in str(record) and "13812345678" not in str(record)
        assert "cookie" not in record and "user" not in record
    asyncio.run(scenario())


@pytest.mark.parametrize("url", [
    "https://other.douyin.com/observed", "https://creator.douyin.com/upload/video",
    "https://creator.douyin.com/api/log", "https://creator.douyin.com/report",
    "https://creator.douyin.com/collect", "https://creator.douyin.com/metrics",
    "https://creator.douyin.com/monitor",
])
def test_diagnostics_excludes_other_origins_upload_and_telemetry(url):
    frame = object()
    diagnostic = publish._SubmitDiagnostics(SimpleNamespace(main_frame=frame, url=publish.UPLOAD_URL))
    diagnostic.active = True
    diagnostic.request(SimpleNamespace(method="POST", url=url, frame=frame))
    assert diagnostic.requests == []


def test_visible_validation_error_collected():
    error = SimpleNamespace(is_visible=AsyncMock(return_value=True), inner_text=AsyncMock(return_value="请填写作品标题"))
    page = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(count=AsyncMock(return_value=1), nth=lambda i: error)))
    assert asyncio.run(publish._validation_errors(page)) == "请填写作品标题"


@pytest.mark.parametrize("actual,expected", [("标题", True), ("旧标题", False), ("", False)])
def test_fill_requires_readback(actual, expected):
    element = SimpleNamespace(wait_for=AsyncMock(), click=AsyncMock(), fill=AsyncMock(),
                              evaluate=AsyncMock(return_value=actual))
    page = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(first=element)))
    assert asyncio.run(publish._fill_first(page, ["input[placeholder*=标题]"], "标题")) is expected


def test_title_selectors_do_not_target_arbitrary_semi_input():
    assert "input.semi-input" not in publish._TITLE_SEL


def test_debug_directory_does_not_depend_on_cwd():
    from pathlib import Path
    assert publish._DEBUG_DIR == Path(publish.__file__).resolve().parents[3] / "data" / "debug"
    assert publish._DEBUG_DIR.is_absolute()


@pytest.mark.parametrize("upload_text", ["作品上传中 上传完成后将自动发布 5%", "内容管理", None])
def test_pending_upload_survives_manager_lifecycle(monkeypatch, upload_text):
    """执行真实发布入口及管理器生命周期方法，只替换浏览器边界。"""
    from app.browser.manager import BrowserManager
    from app.browser.identity import Identity
    from app.browser import manager as browser_module

    async def scenario():
        identity = Identity(91, "unused-profile", platform="douyin")
        manager = BrowserManager("test-ua", max_live=1, session_idle_seconds=1)
        listeners = {}
        page = SimpleNamespace(
            url=publish.UPLOAD_URL, on=Mock(), remove_listener=Mock(), goto=AsyncMock(),
            wait_for_timeout=AsyncMock(),
            inner_text=AsyncMock(return_value=upload_text),
            locator=Mock(return_value=SimpleNamespace(first=SimpleNamespace(set_input_files=AsyncMock()))),
            get_by_text=Mock(return_value=SimpleNamespace(first=SimpleNamespace(is_visible=AsyncMock(return_value=False)))),
        )
        if upload_text is None:
            page.inner_text.side_effect = RuntimeError("页面正在切换")
        context = SimpleNamespace(new_page=AsyncMock(return_value=page), pages=[])
        context.on = lambda event, callback: listeners.setdefault(event, []).append(callback)

        async def close():
            for callback in listeners.get("close", []):
                callback()
        context.close = AsyncMock(side_effect=close)
        launch = AsyncMock(return_value=context)
        monkeypatch.setattr(manager, "_launch_persistent", launch)
        monkeypatch.setattr(browser_module, "capture_window_snapshot", lambda *args: None)
        monkeypatch.setattr(browser_module, "bring_window_to_front", lambda *args: None)
        monkeypatch.setattr(publish, "_wait_editor", AsyncMock(return_value=True))
        monkeypatch.setattr(publish, "_fill_first", AsyncMock(return_value=True))
        monkeypatch.setattr(publish, "_apply_publish_settings", AsyncMock())
        monkeypatch.setattr(publish, "_validation_errors", AsyncMock(return_value=""))
        monkeypatch.setattr(publish, "_dump", AsyncMock(return_value="offline.png"))

        async def click(**kwargs):
            page.url = "https://creator.douyin.com/creator-micro/content/manage"
        button = SimpleNamespace(click=AsyncMock(side_effect=click), is_enabled=AsyncMock(return_value=True),
                                 scroll_into_view_if_needed=AsyncMock())
        monkeypatch.setattr(publish, "_primary_publish_button", AsyncMock(return_value=button))
        result = await publish.publish_douyin(manager, identity, "{}", "video", "标题", "", [__file__])
        assert result[2].startswith("write_uncertain:")
        assert manager.has_pending_write(identity.key)
        context.close.assert_not_awaited()
        manager._last_used[identity.key] = 0
        assert await manager.collect_idle_sessions(now=100) == 0
        await manager._evict_if_needed()
        for operation in (lambda: manager.open_headed(identity), lambda: manager.close_context(identity.key)):
            with pytest.raises(RuntimeError, match="write_uncertain"):
                await operation()
        duplicate = await publish.publish_douyin(manager, identity, "{}", "video", "标题", "", [__file__])
        assert duplicate[2].startswith("write_uncertain:")
        button.click.assert_awaited_once()
        launch.assert_awaited_once()
        context.close.assert_not_awaited()
        assert sum(call.args == (2000,) for call in page.wait_for_timeout.await_args_list) >= 150
        assert manager.release_pending_write(identity.key, context)
        assert await manager.collect_idle_sessions(now=100) == 1
        context.close.assert_awaited_once()
        assert not manager.has_pending_write(identity.key)
        # 第二次打开后模拟用户直接关闭真实context事件，保护必须自行清除。
        reopened = await manager.open_write_context(identity)
        assert manager.has_pending_write(identity.key)
        await reopened.close()
        assert not manager.has_pending_write(identity.key)
        assert identity.key not in manager._contexts
    asyncio.run(scenario())


def test_manual_context_close_releases_pending_write(monkeypatch):
    from app.browser.manager import BrowserManager
    manager = BrowserManager("test-ua")
    context = SimpleNamespace()
    manager._contexts[1] = context
    manager._pending_writes[1] = context
    manager._forget_closed_context(context)
    assert not manager.has_pending_write(1)
    assert 1 not in manager._contexts
