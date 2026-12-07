"""视频号发表边界离线回归，不连接平台或数据库。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.platforms.channels import publish


@pytest.mark.parametrize("actual,visible,expected", [("完整正文", True, True), ("被截断", True, False), ("完整正文", False, False)])
def test_fill_requires_visible_editor_and_exact_readback(actual, visible, expected):
    editor = SimpleNamespace(is_visible=AsyncMock(return_value=visible),
                             fill=AsyncMock(), evaluate=AsyncMock(return_value=actual))
    frame = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(
        count=AsyncMock(return_value=1), nth=lambda index: editor)))
    assert asyncio.run(publish._fill_visible_verified(
        SimpleNamespace(frames=[frame]), ["input"], "完整正文")) is expected
    assert editor.fill.await_count == int(visible)


def test_unsupported_middle_dot_rejected_before_browser_opens():
    manager = SimpleNamespace(open_headed=AsyncMock())
    result = asyncio.run(publish.publish_channels(
        manager, None, "{}", "video", "《后来》· 其实是我先走的", "", [__file__]))
    assert "间隔点" in result[2]
    assert "未提交" in result[2]
    manager.open_headed.assert_not_awaited()


def test_title_limit_does_not_change_original_title():
    title = "《后来》· 其实是我先走的"
    assert len(title) == 13
    manager = SimpleNamespace(open_headed=AsyncMock())
    result = asyncio.run(publish.publish_channels(manager, None, "{}", "video", "长" * 17, "", [__file__]))
    assert "不会自动截断" in result[2]
    manager.open_headed.assert_not_awaited()


@pytest.mark.parametrize("title,body", [("本次标题", ""), ("", "本次正文")])
def test_unconfirmed_content_never_reaches_submit(monkeypatch, title, body):
    page = SimpleNamespace(url=publish.CREATE_URL_VIDEO, goto=AsyncMock(), wait_for_timeout=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    manager = SimpleNamespace(open_headed=AsyncMock(return_value=context))
    monkeypatch.setattr(publish, "_find_in_frames", AsyncMock(return_value=(SimpleNamespace(set_input_files=AsyncMock()), None)))
    monkeypatch.setattr(publish, "_fill_visible_verified", AsyncMock(return_value=False))
    monkeypatch.setattr(publish, "_collect_diag", AsyncMock(return_value="真实错误"))
    submit = AsyncMock()
    monkeypatch.setattr(publish, "_publish_button", submit)
    result = asyncio.run(publish.publish_channels(manager, None, "{}", "video", title, body, [__file__]))
    assert result[0] is False
    assert "未提交" in result[2]
    submit.assert_not_awaited()


def test_diagnostic_redacts_private_identifiers_and_keeps_business_error():
    result = publish._redact_diag("手机号13800138000 邮箱name@example.com token=secret 缺少封面，请上传封面")
    assert "13800138000" not in result
    assert "name@example.com" not in result
    assert "secret" not in result
    assert "缺少封面，请上传封面" in result


def test_collect_diag_records_shadow_dialog_errors_and_fields():
    frame = SimpleNamespace(evaluate=AsyncMock(return_value="缺少封面 13800138000"))
    result = asyncio.run(publish._collect_diag(SimpleNamespace(frames=[frame]), "offline"))
    script = frame.evaluate.call_args.args[0]
    assert "el.shadowRoot" in script
    assert "const errors" in script
    assert "const fields" in script
    assert "validationMessage" in script
    assert "dialogs=" in script
    assert "缺少封面" in result
    assert "13800138000" not in result


def test_publish_button_skips_hidden_and_non_publish_controls():
    cancel = SimpleNamespace(is_visible=AsyncMock(return_value=True), inner_text=AsyncMock(return_value="取消"))
    hidden = SimpleNamespace(is_visible=AsyncMock(return_value=False), inner_text=AsyncMock(return_value="发表"))
    target = SimpleNamespace(is_visible=AsyncMock(return_value=True), inner_text=AsyncMock(return_value="发表"))
    controls = [cancel, hidden, target]
    frame = SimpleNamespace(locator=Mock(return_value=SimpleNamespace(
        count=AsyncMock(return_value=3), nth=lambda index: controls[index])))
    assert asyncio.run(publish._publish_button(SimpleNamespace(frames=[frame]))) is target


@pytest.mark.parametrize("state", ["blocked", "unknown", "click_error", "success"])
def test_submit_boundary_and_best_effort(monkeypatch, state):
    notices = SimpleNamespace(count=AsyncMock(return_value=1 if state == "success" else 0),
                              nth=lambda index: SimpleNamespace(is_visible=AsyncMock(return_value=True)))
    frame = SimpleNamespace(get_by_text=Mock(return_value=notices))
    page = SimpleNamespace(url=publish.CREATE_URL_VIDEO, frames=[frame],
                           goto=AsyncMock(), wait_for_timeout=AsyncMock())
    context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
    manager = SimpleNamespace(open_headed=AsyncMock(return_value=context))
    upload = SimpleNamespace(set_input_files=AsyncMock())
    button = SimpleNamespace(click=AsyncMock())

    async def click(**kwargs):
        if state == "blocked" and kwargs.get("trial"):
            raise RuntimeError("真实弹层遮挡")
        if state == "click_error" and not kwargs.get("trial"):
            raise RuntimeError("点击后连接断开")

    button.click.side_effect = click
    monkeypatch.setattr(publish, "_find_in_frames", AsyncMock(return_value=(upload, frame)))
    monkeypatch.setattr(publish, "_publish_button", AsyncMock(return_value=button))
    monkeypatch.setattr(publish, "_set_location", AsyncMock())
    monkeypatch.setattr(publish, "_collect_diag", AsyncMock(return_value="dialogs=[真实提示正文]"))
    from app.platforms import declaration
    monkeypatch.setattr(declaration, "apply_ai_declaration", AsyncMock(return_value=False))
    result = asyncio.run(publish.publish_channels(
        manager, None, "{}", "video", "", "", [__file__],
        timeout_seconds=2, ai_declaration="ai_best_effort"))
    real_clicks = [call for call in button.click.call_args_list if not call.kwargs.get("trial")]
    assert len(real_clicks) == (0 if state == "blocked" else 1)
    assert all(not call.kwargs.get("force") for call in button.click.call_args_list)
    assert result[0] is (state == "success")
    assert result[1] == ""
    assert "warn:" in result[2]
    if state in {"unknown", "click_error"}:
        assert result[2].startswith("write_uncertain:")
    if state == "blocked":
        assert "未提交" in result[2]
        assert "真实提示正文" in result[2]
        assert not result[2].startswith("write_uncertain:")
    context.close.assert_awaited_once()
