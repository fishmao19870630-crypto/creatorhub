import asyncio
import inspect
import json
import random
import shutil
import subprocess
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.browser.identity import Identity
from app.browser.manager import BrowserManager
from app.browser import account_hub, xhs_fetcher
from app.browser.xhs_interaction import (
    XhsInteractionPolicy,
    XhsVisibleActionGate,
    XhsTextVerificationError,
    _READ_EDITOR_TEXT,
)


class _Mouse:
    def __init__(self):
        self.wheels = []

    async def wheel(self, x, y):
        self.wheels.append((x, y))


class _Keyboard:
    def __init__(self, page):
        self.page = page
        self.insertions = []

    async def insert_text(self, text):
        self.insertions.append(text)
        self.page.focused.value = text


class _Page:
    def __init__(self):
        self.mouse = _Mouse()
        self.keyboard = _Keyboard(self)
        self.focused = None
        self.front_calls = 0
        self.goto_calls = []
        self.closed = False
        self.url = "about:blank"

    def is_closed(self):
        return self.closed

    async def bring_to_front(self):
        self.front_calls += 1

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))

    async def title(self):
        return "小红书"

    async def close(self):
        self.closed = True


class _Locator:
    def __init__(self, page):
        self.page = page
        self.value = "旧值"
        self.calls = []

    async def wait_for(self, **kwargs):
        self.calls.append(("wait_for", kwargs))

    async def scroll_into_view_if_needed(self, **kwargs):
        self.calls.append(("scroll", kwargs))

    async def is_enabled(self):
        return True

    async def hover(self):
        self.calls.append(("hover", {}))

    async def click(self):
        self.calls.append(("click", {}))
        self.page.focused = self

    async def focus(self):
        self.calls.append(("focus", {}))
        self.page.focused = self

    async def press(self, key):
        self.calls.append(("press", key))
        if key in {"Backspace", "Delete"}:
            self.value = ""

    async def press_sequentially(self, text, **kwargs):
        self.calls.append(("type", text, kwargs))
        self.value += text

    async def input_value(self, **_kwargs):
        return self.value


class XhsInteractionTests(unittest.TestCase):
    def test_xhs_account_hub_uses_locator_actions_not_javascript_clicks(self):
        self.assertFalse(hasattr(account_hub, "_XHS_OPEN_STAT_JS"))
        self.assertEqual(
            account_hub._FOLLOW_NAV["xhs"]["open"]["following"],
            ["xhs:关注"],
        )
        dm_source = inspect.getsource(account_hub.fetch_dm_conversations)
        self.assertNotIn("xhs im-entry jump", dm_source)

    def test_xhs_account_hub_visible_tasks_share_the_global_gate(self):
        for function in (
                account_hub.fetch_follows,
                account_hub.fetch_dm_conversations,
                account_hub.do_follow,
                account_hub.send_dm):
            with self.subTest(function=function.__name__):
                self.assertIn("visible_action", inspect.getsource(function))

    def test_xhs_account_hub_pages_use_manager_proxy_hooks(self):
        self.assertIn(
            "mgr.new_page", inspect.getsource(account_hub._open_target_profile))
        self.assertIn("mgr.new_page", inspect.getsource(account_hub.send_dm))

    def test_xhs_profile_stat_click_uses_visible_scored_locator(self):
        class Candidate:
            def __init__(self, text, parent=None):
                self.text = text
                self.parent = parent or self

            async def is_visible(self):
                return True

            def locator(self, selector):
                self.assert_parent_selector = selector
                return self.parent

            async def inner_text(self):
                return self.text

        class Collection:
            def __init__(self, items):
                self.items = items

            async def count(self):
                return len(self.items)

            def nth(self, index):
                return self.items[index]

        weak_parent = Candidate("关注")
        strong_parent = Candidate("12 关注")
        candidates = Collection([
            Candidate("关注", weak_parent),
            Candidate("关注", strong_parent),
        ])

        class Root:
            async def count(self):
                return 1

            async def is_visible(self):
                return True

            def get_by_text(self, text, exact):
                self.lookup = (text, exact)
                return candidates

        root = Root()

        class First:
            @property
            def first(self):
                return root

        class Page:
            def locator(self, selector):
                self.selector = selector
                return First()

        async def scenario():
            manager = type("Manager", (), {})()
            manager.xhs_interaction = type("Interaction", (), {})()
            manager.xhs_interaction.click_visible = AsyncMock()
            clicked = await account_hub._click_xhs_profile_stat(
                manager, Page(), "关注")
            self.assertTrue(clicked)
            manager.xhs_interaction.click_visible.assert_awaited_once_with(
                strong_parent)

        asyncio.run(scenario())

    def test_xhs_fetcher_has_no_instant_fill_fixed_wait_or_large_scroll(self):
        source = inspect.getsource(xhs_fetcher)

        self.assertNotIn(".fill(", source)
        self.assertNotIn("wait_for_timeout", source)
        self.assertNotIn("scrollTop", source)
        wheel_amounts = [
            int(value) for value in re.findall(
                r"mouse\.wheel\(\s*0\s*,\s*(\d+)", source)
        ]
        self.assertTrue(all(amount <= 900 for amount in wheel_amounts))

    def test_visible_gate_serializes_accounts_and_recovers_after_cancel(self):
        async def scenario():
            gate = XhsVisibleActionGate()
            events = []
            first_entered = asyncio.Event()

            async def first():
                async with gate.acquire(1):
                    events.append("first-in")
                    first_entered.set()
                    await asyncio.Event().wait()

            async def second():
                async with gate.acquire(2):
                    events.append("second-in")

            task = asyncio.create_task(first())
            await first_entered.wait()
            second_task = asyncio.create_task(second())
            await asyncio.sleep(0)
            self.assertEqual(events, ["first-in"])
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await second_task
            self.assertEqual(events, ["first-in", "second-in"])
            self.assertIsNone(gate.active_account)

        asyncio.run(scenario())

    def test_visible_gate_is_reentrant_for_one_logical_task(self):
        async def scenario():
            gate = XhsVisibleActionGate()
            events = []
            async with gate.acquire(1):
                events.append("outer")
                async with gate.acquire(1):
                    events.append("inner")
            self.assertEqual(events, ["outer", "inner"])
            self.assertIsNone(gate.active_account)

        asyncio.run(asyncio.wait_for(scenario(), timeout=0.5))

    def test_visible_action_keeps_resident_context_after_outermost_action(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp, xhs_browser_mode="cdp")
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=19,
                    profile_dir=str(Path(tmp) / "acc_19"),
                    identity_mode="native",
                    platform="xhs",
                )
                async with manager.visible_action(identity):
                    async with manager.visible_action(identity):
                        manager.close_context.assert_not_awaited()
                manager.close_context.assert_not_awaited()

        asyncio.run(scenario())

    def test_manual_visible_action_can_keep_context_open(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp, xhs_browser_mode="cdp")
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=20,
                    profile_dir=str(Path(tmp) / "acc_20"),
                    identity_mode="native",
                    platform="xhs",
                )
                async with manager.visible_action(
                        identity, keep_context=True):
                    pass
                manager.close_context.assert_not_awaited()

        asyncio.run(scenario())

    def test_batched_visible_page_keeps_context_for_the_next_note(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp, xhs_browser_mode="cdp")
                page = _Page()

                class Context:
                    async def new_page(self):
                        return page

                manager.context_for = AsyncMock(return_value=Context())
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=21,
                    profile_dir=str(Path(tmp) / "acc_21"),
                    identity_mode="native",
                    platform="xhs",
                )
                with patch(
                        "app.browser.manager.bring_window_to_front",
                        return_value=True):
                    async with manager.visible_page(
                            identity, keep_context=True):
                        pass
                manager.close_context.assert_not_awaited()
                self.assertFalse(page.closed)
                self.assertEqual(page.goto_calls, [])

                # The next task leases the exact same native tab instead of
                # creating a new CDP page or relaunching Chromium.
                with patch(
                        "app.browser.manager.bring_window_to_front",
                        return_value=True):
                    async with manager.visible_page(
                            identity, keep_context=True) as reused:
                        self.assertIs(reused, page)

        asyncio.run(scenario())

    def test_resident_page_removes_only_task_local_response_listeners(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                class EventPage(_Page):
                    def __init__(self):
                        super().__init__()
                        self.callbacks = {"response": []}

                    def on(self, event, callback):
                        self.callbacks.setdefault(event, []).append(callback)

                    def listeners(self, event):
                        return list(self.callbacks.get(event, ()))

                    def remove_listener(self, event, callback):
                        self.callbacks[event].remove(callback)

                page = EventPage()

                class Context:
                    pages = [page]

                    async def new_page(self):
                        return page

                    def listeners(self, _event):
                        return []

                    def remove_listener(self, _event, _callback):
                        return None

                context = Context()
                manager = BrowserManager("UA", tmp)
                identity = Identity(
                    account_id=24,
                    profile_dir=str(Path(tmp) / "acc_24"),
                    identity_mode="native",
                    platform="xhs",
                )
                manager.context_for = AsyncMock(return_value=context)
                manager._contexts[identity.key] = context
                baseline = lambda _response: None
                temporary = lambda _response: None
                page.on("response", baseline)

                with patch(
                        "app.browser.manager.bring_window_to_front",
                        return_value=True):
                    async with manager.visible_page(identity) as leased:
                        leased.on("response", temporary)

                self.assertEqual(page.listeners("response"), [baseline])

        asyncio.run(scenario())

    def test_scroll_steps_are_bounded_and_predicate_stops_early(self):
        async def scenario():
            page = _Page()
            sleeps = []

            async def record_sleep(delay):
                sleeps.append(delay)

            policy = XhsInteractionPolicy(
                rng=random.Random(7), sleep=record_sleep)

            async def ready():
                return len(page.mouse.wheels) >= 3

            found = await policy.scroll_until(page, ready, max_steps=12)
            self.assertTrue(found)
            self.assertEqual(len(page.mouse.wheels), 3)
            self.assertTrue(all(
                350 <= abs(y) <= 900 for _x, y in page.mouse.wheels))
            self.assertTrue(all(0.18 <= delay <= 0.52 for delay in sleeps))

        asyncio.run(scenario())

    def test_short_text_is_typed_one_character_at_a_time(self):
        async def scenario():
            page = _Page()
            locator = _Locator(page)
            sleeps = []

            async def record_sleep(delay):
                sleeps.append(delay)

            policy = XhsInteractionPolicy(
                rng=random.Random(3), sleep=record_sleep)
            await policy.type_short(locator, "露营")

            typed = [call[1] for call in locator.calls if call[0] == "type"]
            self.assertEqual(typed, ["露", "营"])
            self.assertEqual(await locator.input_value(), "露营")
            # Focus, two keypress pauses, then a separate text-review dwell.
            self.assertEqual(len(sleeps), 5)
            self.assertTrue(all(0.06 <= delay <= 0.16 for delay in sleeps[:3]))
            self.assertTrue(0.08 <= sleeps[3] <= 0.18)
            self.assertGreaterEqual(sleeps[-1], 0.765)

        asyncio.run(scenario())

    def test_reading_pause_grows_with_visible_content_but_stays_bounded(self):
        async def scenario():
            short_sleeps = []
            long_sleeps = []

            async def short_sleep(delay):
                short_sleeps.append(delay)

            async def long_sleep(delay):
                long_sleeps.append(delay)

            short = XhsInteractionPolicy(
                rng=random.Random(11), sleep=short_sleep)
            long = XhsInteractionPolicy(
                rng=random.Random(11), sleep=long_sleep)
            short_delay = await short.reading_pause(content_length=80)
            long_delay = await long.reading_pause(content_length=3000)

            self.assertGreater(long_delay, short_delay)
            self.assertGreaterEqual(short_delay, 0.4)
            self.assertLessEqual(long_delay, 7.68)

        asyncio.run(scenario())

    def test_short_text_preserves_punctuation_and_pauses_at_sentence_end(self):
        async def scenario():
            locator = _Locator(_Page())
            sleeps = []

            async def record_sleep(delay):
                sleeps.append(delay)

            policy = XhsInteractionPolicy(rng=random.Random(3), sleep=record_sleep)
            await policy.type_short(locator, "你好！")
            self.assertEqual(await locator.input_value(), "你好！")
            self.assertEqual(len(sleeps), 7)
            self.assertTrue(all(0.06 <= d <= 0.16 for d in sleeps[:4]))
            self.assertTrue(0.2 <= sleeps[4] <= 0.55)
            self.assertTrue(0.08 <= sleeps[5] <= 0.18)
            self.assertGreater(sleeps[-1], sleeps[4])

        asyncio.run(scenario())

    def test_cancellation_during_input_stops_before_next_character(self):
        async def scenario():
            locator = _Locator(_Page())

            async def cancel_after_first_character(_delay):
                if locator.value == "a":
                    raise asyncio.CancelledError()

            policy = XhsInteractionPolicy(sleep=cancel_after_first_character)
            with self.assertRaises(asyncio.CancelledError):
                await policy.type_short(locator, "abcdef")
            self.assertEqual(await locator.input_value(), "a")

        asyncio.run(scenario())

    def test_long_text_uses_one_controlled_insert(self):
        async def scenario():
            page = _Page()
            locator = _Locator(page)
            policy = XhsInteractionPolicy(
                rng=random.Random(1), sleep=AsyncMock())

            await policy.insert_long(locator, "这是一段较长正文", page=page)

            self.assertEqual(page.keyboard.insertions, ["这是一段较长正文"])
            self.assertEqual(await locator.input_value(), "这是一段较长正文")
            self.assertFalse(any(
                call[0] == "type" for call in locator.calls))

        asyncio.run(scenario())

    def test_title_maxlength_truncation_is_rejected_without_retyping(self):
        async def scenario():
            class LimitedLocator(_Locator):
                async def press_sequentially(self, text, **kwargs):
                    await super().press_sequentially(text, **kwargs)
                    self.value = self.value[:3]

            locator = LimitedLocator(_Page())
            with self.assertRaises(XhsTextVerificationError) as caught:
                await XhsInteractionPolicy(sleep=AsyncMock()).type_short(
                    locator, "四个字符", field="title")
            self.assertIn("字段=标题", str(caught.exception))
            self.assertIn("预期长度=4；实际长度=3；首差异位置=3", str(caught.exception))
            self.assertEqual(sum(call[0] == "type" for call in locator.calls), 4)

        asyncio.run(scenario())

    def test_text_verification_requires_two_consecutive_exact_reads(self):
        async def scenario():
            policy = XhsInteractionPolicy(sleep=AsyncMock())
            locator = _Locator(_Page())
            expected = "第一段\n第二段\n#露营 #生活\n"
            locator.input_value = AsyncMock(side_effect=[
                "第一", expected, "短暂丢字", expected, expected])
            await policy._verify_text(locator, expected, field="body")
            self.assertEqual(locator.input_value.await_count, 5)
            self.assertEqual(policy.sleep.await_count, 4)

        asyncio.run(scenario())

    def test_text_verification_rejects_missing_characters_spaces_and_empty_lines(self):
        async def scenario():
            expected = "第一段\n第二段\n#露营 #生活\n"
            for actual in (
                    expected[:-1], expected + "\n", expected.replace("二", ""),
                    expected.replace("#露营", "露营"), " " + expected,
                    expected.replace("\n", "\n\n", 1)):
                with self.subTest(actual=repr(actual)):
                    locator = _Locator(_Page())
                    locator.input_value = AsyncMock(return_value=actual)
                    policy = XhsInteractionPolicy(sleep=AsyncMock())
                    with self.assertRaises(XhsTextVerificationError) as caught:
                        await policy._verify_text(locator, expected, field="body")
                    self.assertIn("字段=正文", str(caught.exception))
                    self.assertIn("预期长度=", str(caught.exception))
                    self.assertIn("首差异位置=", str(caught.exception))
                    self.assertNotIn("露营", str(caught.exception))
                    self.assertEqual(locator.input_value.await_count, 6)
                    self.assertEqual(policy.sleep.await_count, 5)

        asyncio.run(scenario())

    def test_text_verification_rejects_unstable_reads_even_if_last_read_matches(self):
        async def scenario():
            locator = _Locator(_Page())
            locator.input_value = AsyncMock(side_effect=["缺字", "完整"] * 3)
            with self.assertRaises(XhsTextVerificationError) as caught:
                await XhsInteractionPolicy(sleep=AsyncMock())._verify_text(
                    locator, "完整", field="title")
            self.assertIn("字段=标题", str(caught.exception))
            self.assertEqual(locator.input_value.await_count, 6)

        asyncio.run(scenario())

    def test_text_verification_normalizes_only_line_endings(self):
        async def scenario():
            locator = _Locator(_Page())
            locator.input_value = AsyncMock(return_value="一\r\n二\r\n")
            await XhsInteractionPolicy(sleep=AsyncMock())._verify_text(
                locator, "一\n二\n", field="body")
            locator.input_value.assert_awaited()

        asyncio.run(scenario())

    def test_text_verification_redacts_read_errors_and_untrusted_field_names(self):
        async def scenario():
            locator = _Locator(_Page())
            locator.input_value = AsyncMock(side_effect=RuntimeError("秘密身份"))
            locator.evaluate = AsyncMock(side_effect=RuntimeError("秘密正文"))
            with self.assertRaises(XhsTextVerificationError) as caught:
                await XhsInteractionPolicy(sleep=AsyncMock())._verify_text(
                    locator, "秘密内容", field="秘密字段")
            message = str(caught.exception)
            self.assertNotIn("秘密", message)
            self.assertIn("字段=文本", message)
            self.assertIn("状态=读取失败", message)

        asyncio.run(scenario())

    def test_contenteditable_uses_semantic_dom_read_and_stable_verification(self):
        async def scenario():
            locator = _Locator(_Page())
            locator.input_value = AsyncMock(side_effect=RuntimeError("不是表单控件"))
            locator.evaluate = AsyncMock(return_value="一\n二\n#话题\n")
            await XhsInteractionPolicy(sleep=AsyncMock())._verify_text(
                locator, "一\n二\n#话题\n", field="body")
            self.assertEqual(locator.evaluate.await_count, 2)
            locator.evaluate.assert_awaited_with(_READ_EDITOR_TEXT)

        asyncio.run(scenario())

    @unittest.skipUnless(shutil.which("node"), "DOM语义脚本测试需要Node.js")
    def test_dom_reader_preserves_paragraph_topic_and_trailing_empty_lines(self):
        script = r"""
const read = READ_SCRIPT;
const text = value => ({nodeType: 3, nodeName: '#text', nodeValue: value});
const node = (tag, ...children) => ({nodeType: 1, nodeName: tag, tagName: tag, childNodes: children});
const cases = [
    [node('DIV', node('P', text('一')), node('P', text('二'))), '一\n二'],
    [node('DIV', node('DIV', text('一')), node('DIV', text('二'))), '一\n二'],
    [node('DIV', text('一'), node('BR'), text('二')), '一\n二'],
    [node('DIV', node('P', text('一')), node('P', node('BR')), node('P', text('二'))), '一\n\n二'],
    [node('DIV', node('P', text('一')), node('P', node('BR'))), '一\n'],
    [node('DIV', node('P', text('一')), node('P', node('BR')), node('P', node('BR'))), '一\n\n'],
    [node('DIV', node('P', text('正文')), node('P', node('SPAN', text('#话题')), text(' #生活'))), '正文\n#话题 #生活'],
    [node('DIV', node('P', text('一'), node('BR'), text('二')), node('P', text('三'))), '一\n二\n三'],
    [node('DIV', text(' 一 ')), ' 一 '],
    [node('DIV', node('P', text('一'), node('BR'))), '一'],
    [node('DIV', node('P', text('一'), node('BR'), node('BR'))), '一\n'],
    [node('DIV', node('P', text('一'), node('BR'), node('BR'), node('BR'))), '一\n\n'],
    [node('DIV', text('一'), node('SPAN', node('BR')), text('二')), '一\n二'],
];
for (const [root, expected] of cases) {
    const actual = read(root);
    if (actual !== expected) throw new Error(JSON.stringify({actual, expected}));
}
process.stdout.write(JSON.stringify(cases.map(([root]) => read(root))));
""".replace("READ_SCRIPT", _READ_EDITOR_TEXT)
        result = subprocess.run(
            [shutil.which("node"), "-e", script], check=True,
            capture_output=True, encoding="utf-8")
        self.assertEqual(len(json.loads(result.stdout)), 13)

    def test_visible_page_closes_temporary_page_and_one_shot_context(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp, xhs_browser_mode="cdp")
                page = _Page()

                class Context:
                    close = AsyncMock()

                    async def new_page(self):
                        return page

                context = Context()
                manager.context_for = AsyncMock(return_value=context)
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=9,
                    profile_dir=str(Path(tmp) / "acc_9"),
                    identity_mode="native",
                    platform="xhs",
                )
                with patch(
                        "app.browser.manager.bring_window_to_front",
                        return_value=True):
                    async with manager.visible_page(
                            identity, url="https://www.xiaohongshu.com/",
                            keep_context=False) as leased:
                        self.assertIs(leased, page)

                self.assertTrue(page.closed)
                context.close.assert_not_awaited()
                manager.close_context.assert_awaited_once_with(identity.key)
                self.assertEqual(page.front_calls, 1)
                self.assertEqual(page.goto_calls[0][0],
                                 "https://www.xiaohongshu.com/")

        asyncio.run(scenario())

    def test_visible_page_reuses_fingerprint_chromium_startup_tab(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp)
                startup_page = _Page()

                class Context:
                    pages = [startup_page]
                    new_page = AsyncMock(side_effect=AssertionError(
                        "不应新建自动化标签页"))

                context = Context()
                manager.context_for = AsyncMock(return_value=context)
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=19,
                    profile_dir=str(Path(tmp) / "account-19"),
                    identity_mode="native",
                    browser_backend="fingerprint_chromium",
                    platform="xhs",
                )

                with patch(
                        "app.browser.manager.bring_window_to_front",
                        return_value=True):
                    async with manager.visible_page(
                            identity,
                            url="https://www.xiaohongshu.com/",
                            keep_context=False) as leased:
                        self.assertIs(leased, startup_page)

                context.new_page.assert_not_awaited()
                self.assertTrue(startup_page.closed)
                self.assertEqual(
                    startup_page.goto_calls[0][0],
                    "https://www.xiaohongshu.com/",
                )
                manager.close_context.assert_awaited_once_with(identity.key)

        asyncio.run(scenario())

    def test_background_visible_page_reuses_tab_without_stealing_focus(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp, resident_sessions=True)
                startup_page = _Page()

                class Context:
                    pages = [startup_page]
                    new_page = AsyncMock(side_effect=AssertionError(
                        "background lease should reuse startup tab"))

                context = Context()
                manager.context_for = AsyncMock(return_value=context)
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=29,
                    profile_dir=str(Path(tmp) / "account-29"),
                    identity_mode="native",
                    platform="xhs",
                )

                with patch(
                        "app.browser.manager.bring_window_to_front",
                        return_value=True) as bring:
                    async with manager.visible_page(
                            identity, url="https://www.xiaohongshu.com/chat",
                            foreground=False) as leased:
                        self.assertIs(leased, startup_page)

                context.new_page.assert_not_awaited()
                self.assertEqual(startup_page.front_calls, 0)
                self.assertFalse(startup_page.closed)
                bring.assert_not_called()
                manager.close_context.assert_not_awaited()

        asyncio.run(scenario())

    def test_background_page_adopts_one_restored_chat_tab(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                manager = BrowserManager("UA", tmp, resident_sessions=True)
                old_chat = _Page()
                old_chat.url = "https://www.xiaohongshu.com/chat"
                newest_chat = _Page()
                newest_chat.url = "https://www.xiaohongshu.com/chat/"

                class Context:
                    pages = [old_chat, newest_chat]
                    new_page = AsyncMock(side_effect=AssertionError(
                        "restored chat tab should be adopted"))

                context = Context()
                manager.context_for = AsyncMock(return_value=context)
                manager.close_context = AsyncMock()
                identity = Identity(
                    account_id=39,
                    profile_dir=str(Path(tmp) / "account-39"),
                    identity_mode="native",
                    platform="xhs",
                )

                async with manager.visible_page(
                        identity, foreground=False) as leased:
                    self.assertIs(leased, newest_chat)

                self.assertTrue(old_chat.closed)
                self.assertFalse(newest_chat.closed)
                context.new_page.assert_not_awaited()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
