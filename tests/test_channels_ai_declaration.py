import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.platforms import declaration as decl


class Locator:
    def __init__(self, items=()):
        self.items = list(items)

    def filter(self, *, has_text):
        return Locator(item for item in self.items if has_text in item.text)

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    @property
    def last(self):
        return self.items[-1]


class Option:
    def __init__(self, text, *, checked=False, visible=True, classes="", aria=""):
        self.text = text
        self.checked = checked
        self.visible = visible
        self.classes = classes
        self.aria = aria
        self.clicks = 0

    async def is_visible(self):
        return self.visible

    async def inner_text(self):
        return self.text

    async def is_checked(self, **kwargs):
        return self.checked

    async def get_attribute(self, name):
        return {"class": self.classes, "aria-checked": self.aria}.get(name)

    def locator(self, selector):
        return Locator()

    async def scroll_into_view_if_needed(self, **kwargs):
        pass

    async def click(self, **kwargs):
        self.clicks += 1


class DeclarationTests(unittest.IsolatedAsyncioTestCase):
    def root(self, options):
        return SimpleNamespace(
            locator=lambda selector: Locator(options),
            get_by_role=lambda *args, **kwargs: Locator(),
        )

    async def test_reads_all_label_variants_and_div_li_span_candidates(self):
        labels = decl.OPTION_TEXT["shipinhao"]
        for state in ({"checked": True}, {"classes": "option is-selected"},
                      {"aria": "true"}):
            with self.subTest(state=state):
                self.assertTrue(await decl._is_selected(
                    self.root([Option(labels[-1], **state)]), labels))

    async def test_label_with_hidden_native_checked_child_is_readable(self):
        label = Option("内容由AI生成")
        label.locator = lambda selector: Locator([Option("", checked=True, visible=False)])
        self.assertTrue(await decl._is_selected(self.root([label]), [label.text]))

    async def test_aria_labelled_role_control_without_inner_text_is_readable(self):
        control = Option("", aria="true")
        root = self.root([])
        root.get_by_role = lambda *args, **kwargs: Locator([control])
        self.assertTrue(await decl._is_selected(root, ["内容由AI生成"]))

    async def test_plain_text_and_unchecked_class_are_not_selection_evidence(self):
        labels = decl.OPTION_TEXT["shipinhao"]
        self.assertFalse(await decl._is_selected(
            self.root([Option(labels[0], classes="unchecked unselected inactive")]), labels))

    async def test_negated_ai_label_is_not_selected_or_clicked(self):
        labels = decl.OPTION_TEXT["shipinhao"]
        option = Option("不含AI生成内容", checked=True)
        self.assertFalse(await decl._is_selected(self.root([option]), labels))
        self.assertFalse(await decl._pick_option(self.root([option]), labels))
        self.assertEqual(option.clicks, 0)

    async def test_hidden_checked_control_is_not_selection_evidence(self):
        labels = decl.OPTION_TEXT["shipinhao"]
        self.assertFalse(await decl._is_selected(
            self.root([Option(labels[0], checked=True, visible=False)]), labels))

    async def test_selected_option_is_not_toggled_off(self):
        option = Option(decl.OPTION_TEXT["shipinhao"][0], classes="is-selected")
        self.assertTrue(await decl._pick_option(self.root([option]), decl.OPTION_TEXT["shipinhao"]))
        self.assertEqual(option.clicks, 0)

    async def test_reads_candidates_after_first_four(self):
        label = decl.OPTION_TEXT["shipinhao"][0]
        self.assertTrue(await decl._is_selected(
            self.root([Option(label) for _ in range(5)] + [Option(label, checked=True)]), [label]))

    async def verify(self, *, selected, panels, confirms, entry=True):
        page = SimpleNamespace(wait_for_timeout=AsyncMock())
        root = object()
        messages = []
        with patch.object(decl, "_is_selected", AsyncMock(side_effect=selected)), \
             patch.object(decl, "_has_open_panel", AsyncMock(side_effect=panels)), \
             patch.object(decl, "_click_confirm", AsyncMock(side_effect=confirms)) as confirm, \
             patch.object(decl, "_click_entry", AsyncMock(return_value=entry)), \
             patch.object(decl, "_roots", return_value=[root]), \
             patch.object(decl, "_pick_option", AsyncMock()) as pick:
            result = await decl._verify_and_save(page, root, ["内容由AI生成"], ["内容声明"], messages.append, 0)
            return result, messages, confirm.await_count, pick.await_count

    async def test_click_without_selection_stops_before_confirmation(self):
        result, logs, confirmations, _ = await self.verify(selected=[False], panels=[], confirms=[])
        self.assertFalse(result)
        self.assertEqual(confirmations, 0)
        self.assertIn("selected_readback", logs[-1])

    async def test_closed_dialog_reopens_and_reads_without_reselecting(self):
        result, logs, confirmations, picks = await self.verify(
            selected=[True, True], panels=[True, False, False], confirms=[True, True])
        self.assertTrue(result)
        self.assertEqual(confirmations, 2)
        self.assertEqual(picks, 0)
        self.assertIn("persisted_readback", logs[-1])

    async def test_reopened_unchecked_state_is_failure(self):
        result, logs, _, picks = await self.verify(
            selected=[True, False], panels=[True, False], confirms=[True])
        self.assertFalse(result)
        self.assertEqual(picks, 0)
        self.assertIn("重开后无选中证据", logs[-1])

    async def test_dialog_stays_open_after_confirm_is_failure(self):
        result, logs, _, _ = await self.verify(selected=[True], panels=[True, True], confirms=[True])
        self.assertFalse(result)
        self.assertIn("弹层仍可见", logs[-1])

    async def test_missing_confirm_button_is_failure(self):
        result, logs, _, _ = await self.verify(selected=[True], panels=[True], confirms=[False])
        self.assertFalse(result)
        self.assertIn("阶段=confirm", logs[-1])

    async def test_cannot_reopen_is_failure(self):
        result, logs, _, _ = await self.verify(
            selected=[True], panels=[True, False], confirms=[True], entry=False)
        self.assertFalse(result)
        self.assertIn("无法重开", logs[-1])

    def panel(self, options):
        panel = Option("")
        button = Option("确定")
        panel.locator = lambda selector: Locator(
            [button] if selector == 'button, [role="button"]' else options)
        panel.get_by_role = lambda *args, **kwargs: Locator()
        return panel, button

    async def test_unrelated_modal_is_not_confirmed_or_detected(self):
        for options in ([], [Option("内容由AI生成", visible=False)],
                        [Option("不含AI生成内容")], [Option("说明：内容由AI生成")]):
            panel, button = self.panel(options)
            root = SimpleNamespace(locator=lambda selector: Locator([panel]))
            self.assertFalse(await decl._click_confirm(root, ["内容由AI生成"]))
            self.assertFalse(await decl._has_open_panel(root, ["内容由AI生成"]))
            self.assertEqual(button.clicks, 0)

    async def test_confirmation_only_clicks_exact_ai_option_panel(self):
        unrelated, wrong_button = self.panel([])
        declaration, correct_button = self.panel([Option("内容由AI生成")])
        root = SimpleNamespace(locator=lambda selector: Locator([unrelated, declaration]))
        self.assertTrue(await decl._has_open_panel(root, ["内容由AI生成"]))
        self.assertTrue(await decl._click_confirm(root, ["内容由AI生成"]))
        self.assertEqual(wrong_button.clicks, 0)
        self.assertEqual(correct_button.clicks, 1)

    async def test_default_labels_still_require_declaration_evidence(self):
        panel, button = self.panel([])
        root = SimpleNamespace(locator=lambda selector: Locator([panel]))
        self.assertFalse(await decl._click_confirm(root))
        self.assertFalse(await decl._has_open_panel(root))
        self.assertEqual(button.clicks, 0)

    async def test_inline_control_requires_second_readback(self):
        for selected in (True, False):
            result, _, _, _ = await self.verify(
                selected=[True, selected], panels=[False], confirms=[False])
            self.assertEqual(result, selected)

    async def test_channels_stops_before_publish_on_declaration_failure(self):
        from app.platforms.channels import publish as channels

        page = SimpleNamespace(url=channels.CREATE_URL_VIDEO, goto=AsyncMock(),
                               wait_for_timeout=AsyncMock(), keyboard=SimpleNamespace(type=AsyncMock()))
        context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
        manager = SimpleNamespace(open_headed=AsyncMock(return_value=context))
        upload = SimpleNamespace(set_input_files=AsyncMock())

        async def fail_declaration(page, platform, *, logger):
            logger("阶段=persisted_readback：无选中证据")
            return False

        with patch.object(channels.Path, "exists", return_value=True), \
             patch.object(channels, "_find_in_frames", AsyncMock(return_value=(upload, None))) as find, \
             patch.object(channels, "_set_location", AsyncMock()), \
             patch.object(decl, "apply_ai_declaration", side_effect=fail_declaration):
            result = await channels.publish_channels(
                manager, None, "{}", "video", "", "", ["mock.mp4"], ai_declaration="ai_generated")
        self.assertFalse(result[0])
        self.assertIn("未点击发表按钮", result[2])
        self.assertIn("persisted_readback", result[2])
        self.assertEqual(find.await_count, 1)
        context.close.assert_awaited_once()

    async def publish_with_mock(self, *, visible=False, click_error=None,
                                wait_error=False, redirect=False, missing_button=False,
                                ai_declaration="none", declaration_result=True):
        from app.platforms.channels import publish as channels

        page = SimpleNamespace(url=channels.CREATE_URL_VIDEO, goto=AsyncMock())
        page.frames = [SimpleNamespace(get_by_text=lambda *args, **kwargs:
                                       Locator([Option("发表成功", visible=visible)]))]

        async def wait(*args):
            if wait_error and publish.click.await_count:
                raise RuntimeError("页面已断开")

        page.wait_for_timeout = AsyncMock(side_effect=wait)

        async def click(**kwargs):
            if kwargs.get("trial"):
                return
            if redirect:
                page.url = "https://channels.weixin.qq.com/platform/post/list"
            if click_error:
                raise click_error

        publish = SimpleNamespace(click=AsyncMock(side_effect=click))
        upload = SimpleNamespace(set_input_files=AsyncMock())
        context = SimpleNamespace(new_page=AsyncMock(return_value=page), close=AsyncMock())
        manager = SimpleNamespace(open_headed=AsyncMock(return_value=context))
        with patch.object(channels.Path, "exists", return_value=True), \
             patch.object(channels, "_find_in_frames", AsyncMock(return_value=(upload, None))), \
             patch.object(channels, "_publish_button", AsyncMock(return_value=None if missing_button else publish)), \
             patch.object(channels, "_set_location", AsyncMock()), \
             patch.object(channels, "_collect_diag", AsyncMock(return_value="mock诊断")), \
             patch.object(decl, "apply_ai_declaration", AsyncMock(return_value=declaration_result)):
            result = await channels.publish_channels(
                manager, None, "{}", "video", "", "", ["mock.mp4"], timeout_seconds=2,
                ai_declaration=ai_declaration)
        context.close.assert_awaited_once()
        return result, publish

    async def test_best_effort_continues_with_unconfirmed_warning(self):
        result, publish = await self.publish_with_mock(
            visible=True, ai_declaration="ai_best_effort", declaration_result=False)
        self.assertTrue(result[0])
        self.assertTrue(result[2].startswith("warn:"))
        self.assertIn("未能确认", result[2])
        self.assertEqual(publish.click.await_count, 2)
        self.assertTrue(publish.click.call_args_list[0].kwargs.get("trial"))
        self.assertNotIn("trial", publish.click.call_args_list[1].kwargs)

    async def test_best_effort_confirmed_has_no_warning(self):
        result, publish = await self.publish_with_mock(
            visible=True, ai_declaration="ai_best_effort", declaration_result=True)
        self.assertEqual(result, (True, "", ""))
        self.assertEqual(publish.click.await_count, 2)
        self.assertTrue(publish.click.call_args_list[0].kwargs.get("trial"))
        self.assertNotIn("trial", publish.click.call_args_list[1].kwargs)

    async def test_hidden_success_text_is_uncertain_not_success(self):
        result, publish = await self.publish_with_mock(visible=False)
        self.assertFalse(result[0])
        self.assertTrue(result[2].startswith("write_uncertain:"))
        self.assertEqual(publish.click.await_count, 2)
        self.assertTrue(publish.click.call_args_list[0].kwargs.get("trial"))
        self.assertNotIn("trial", publish.click.call_args_list[1].kwargs)

    async def test_visible_success_toast_is_success_without_fake_work_url(self):
        result, _ = await self.publish_with_mock(visible=True)
        self.assertEqual(result, (True, "", ""))

    async def test_list_redirect_is_uncertain_not_success(self):
        result, _ = await self.publish_with_mock(redirect=True)
        self.assertFalse(result[0])
        self.assertEqual(result[1], "")
        self.assertTrue(result[2].startswith("write_uncertain:"))

    async def test_list_redirect_preserves_unconfirmed_declaration_warning(self):
        result, publish = await self.publish_with_mock(
            redirect=True, ai_declaration="ai_best_effort", declaration_result=False)
        self.assertFalse(result[0])
        self.assertTrue(result[2].startswith("write_uncertain:"))
        self.assertIn("warn:未能确认", result[2])
        self.assertEqual(publish.click.await_count, 2)
        self.assertTrue(publish.click.call_args_list[0].kwargs.get("trial"))
        self.assertNotIn("trial", publish.click.call_args_list[1].kwargs)

    async def test_click_timeout_preserves_unconfirmed_declaration_warning(self):
        result, publish = await self.publish_with_mock(
            click_error=TimeoutError("点击超时"),
            ai_declaration="ai_best_effort", declaration_result=False)
        self.assertFalse(result[0])
        self.assertTrue(result[2].startswith("write_uncertain:"))
        self.assertIn("warn:未能确认", result[2])
        self.assertEqual(publish.click.await_count, 2)
        self.assertTrue(publish.click.call_args_list[0].kwargs.get("trial"))
        self.assertNotIn("trial", publish.click.call_args_list[1].kwargs)

    async def test_publish_click_timeout_is_uncertain(self):
        result, publish = await self.publish_with_mock(click_error=TimeoutError("点击超时"))
        self.assertFalse(result[0])
        self.assertTrue(result[2].startswith("write_uncertain:"))
        self.assertEqual(publish.click.await_count, 2)
        self.assertTrue(publish.click.call_args_list[0].kwargs.get("trial"))
        self.assertNotIn("trial", publish.click.call_args_list[1].kwargs)

    async def test_exception_after_click_is_uncertain(self):
        result, _ = await self.publish_with_mock(wait_error=True)
        self.assertFalse(result[0])
        self.assertTrue(result[2].startswith("write_uncertain:"))

    async def test_missing_publish_button_is_pre_submit_failure(self):
        result, publish = await self.publish_with_mock(missing_button=True)
        self.assertFalse(result[0])
        self.assertFalse(result[2].startswith("write_uncertain:"))
        publish.click.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
