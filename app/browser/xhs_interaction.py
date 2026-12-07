"""Central, deterministic-testable semantics for visible XHS page actions."""
from __future__ import annotations

import asyncio
import inspect
import random
import sys
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable


_READ_EDITOR_TEXT = r"""el => {
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') return el.value;
    const blocks = new Set(['P', 'DIV', 'LI', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'BLOCKQUOTE', 'PRE']);
    const read = node => {
        if (node.nodeType === 3) return node.nodeValue || '';
        if (node.nodeType !== 1) return '';
        if (node.tagName === 'BR') return '\n';
        const children = Array.from(node.childNodes);
        const paragraph = blocks.has(node.tagName) || node === el;
        let text = '';
        let previousBlock = false;
        children.forEach((child, index) => {
            // 段落末尾 BR 为光标占位；连续 BR 的前几个仍是真实空行。
            if (paragraph && index === children.length - 1 && child.nodeName === 'BR') return;
            const block = blocks.has(child.nodeName);
            if (index > 0 && (block || previousBlock)) text += '\n';
            text += read(child);
            previousBlock = block;
        });
        return text;
    };
    return read(el);
}"""


class XhsTextVerificationError(RuntimeError):
    """仅携带字段和差异位置，不携带用户输入或页面内容。"""


class XhsVisibleActionGate:
    """Permit one active, user-visible Xiaohongshu action on the machine."""

    def __init__(self):
        self._semaphore = asyncio.Semaphore(1)
        self.active_account: Any = None
        self._owner_task: asyncio.Task | None = None
        self._depth = 0

    @property
    def owned_by_current_task(self) -> bool:
        return self._owner_task is asyncio.current_task()

    @asynccontextmanager
    async def acquire(self, account_key: Any):
        current = asyncio.current_task()
        if self._owner_task is current:
            if self.active_account != account_key:
                raise RuntimeError("同一可见操作不可嵌套切换小红书账号")
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        acquired = False
        try:
            await self._semaphore.acquire()
            acquired = True
            self.active_account = account_key
            self._owner_task = current
            self._depth = 1
            yield
        finally:
            if acquired:
                self._depth = 0
                self._owner_task = None
                self.active_account = None
                self._semaphore.release()


class XhsInteractionPolicy:
    """Page-native clicks, input and finite scrolling with bounded cadence."""

    def __init__(
            self, *, rng: random.Random | None = None,
            sleep: Callable[[float], Awaitable[None]] | None = None):
        self.rng = rng or random.SystemRandom()
        self.sleep = sleep or asyncio.sleep
        self._action_count = 0
        self._next_rest_at = int(self.rng.randint(14, 24))

    async def _pause(self, low: float, high: float) -> None:
        await self.sleep(float(self.rng.uniform(low, high)))

    async def pause(self, low: float, high: float) -> None:
        """Public bounded pause for condition-polling loops."""
        if low < 0 or high < low:
            raise ValueError("交互停顿范围无效")
        await self._pause(low, high)

    async def _after_action(self) -> None:
        """Occasionally insert a longer bounded break between action bursts."""
        self._action_count += 1
        if self._action_count < self._next_rest_at:
            return
        self._action_count = 0
        self._next_rest_at = int(self.rng.randint(14, 24))
        await self._pause(1.4, 3.8)

    async def reading_pause(self, *, content_length: int = 0) -> float:
        """Pause after navigation using a bounded content-aware dwell time."""
        length = max(0, min(4000, int(content_length or 0)))
        base = 0.9 + min(5.5, length / 600)
        delay = float(self.rng.uniform(base * 0.85, base * 1.2))
        await self.sleep(delay)
        await self._after_action()
        return delay

    async def click_visible(
            self, locator: Any, *, timeout: int = 10_000) -> None:
        await locator.wait_for(state="visible", timeout=timeout)
        await locator.scroll_into_view_if_needed(timeout=timeout)
        enabled = getattr(locator, "is_enabled", None)
        if callable(enabled):
            for _ in range(20):
                if await enabled():
                    break
                await self._pause(0.05, 0.12)
            else:
                raise RuntimeError("小红书页面控件当前不可用")
        await locator.hover()
        await self._pause(0.18, 0.48)
        await locator.click()
        await self._after_action()

    async def _prepare_input(self, locator: Any) -> None:
        await locator.wait_for(state="visible", timeout=10_000)
        await locator.scroll_into_view_if_needed(timeout=10_000)
        await locator.focus()
        await self._pause(0.06, 0.16)
        modifier = "Meta" if sys.platform == "darwin" else "Control"
        await locator.press(f"{modifier}+A")
        await locator.press("Backspace")

    async def type_short(
            self, locator: Any, text: str, *, field: str = "text") -> None:
        await self._prepare_input(locator)
        # Keep the requested text exact; vary pauses, not content or targets.
        burst_left = int(self.rng.randint(3, 7))
        for character in str(text):
            await locator.press_sequentially(character, delay=0)
            await self._pause(0.06, 0.16)
            burst_left -= 1
            if character in ",，。.!！?？;；:：\n":
                await self._pause(0.2, 0.55)
            elif character.isspace() or burst_left <= 0:
                await self._pause(0.1, 0.3)
                burst_left = int(self.rng.randint(3, 7))
        await self._verify_text(locator, str(text), field=field)
        await self.reading_pause(content_length=len(str(text)))

    async def insert_long(
            self, locator: Any, text: str, *, page: Any | None = None,
            field: str = "text") -> None:
        await self._prepare_input(locator)
        target_page = page or getattr(locator, "page", None)
        if target_page is None or not hasattr(target_page, "keyboard"):
            raise RuntimeError("长文本输入缺少活动页面")
        await target_page.keyboard.insert_text(str(text))
        await self._pause(0.08, 0.18)
        await self._verify_text(locator, str(text), field=field)
        await self.reading_pause(content_length=len(str(text)))

    async def _verify_text(
            self, locator: Any, expected: str, *, field: str = "text") -> None:
        field_name = {
            "title": "标题", "body": "正文", "comment": "评论",
            "text": "文本",
        }.get(field, "文本")
        # 只统一换行编码；空格、空段落、话题字符均参与精确比较。
        expected = expected.replace("\r\n", "\n").replace("\r", "\n")
        actual = ""
        consecutive_matches = 0
        read_failed = False
        for attempt in range(6):
            try:
                try:
                    value = await locator.input_value(timeout=1000)
                except Exception:
                    value = await locator.evaluate(_READ_EDITOR_TEXT)
                if not isinstance(value, str):
                    raise ValueError("文本读回类型无效")
                actual = value.replace("\r\n", "\n").replace("\r", "\n")
                read_failed = False
                consecutive_matches = consecutive_matches + 1 if actual == expected else 0
                if consecutive_matches >= 2:
                    return
            except Exception:
                read_failed = True
                consecutive_matches = 0
            if attempt < 5:
                await self._pause(0.08, 0.18)
        first_difference = next(
            (index for index, (wanted, got) in enumerate(zip(expected, actual))
             if wanted != got), min(len(expected), len(actual)))
        state = "读取失败" if read_failed else "未取得连续两次精确匹配"
        raise XhsTextVerificationError(
            f"小红书文本输入结果与预期不一致；字段={field_name}；"
            f"预期长度={len(expected)}；实际长度={len(actual)}；"
            f"首差异位置={first_difference}；读取次数=6；状态={state}") from None

    async def scroll_step(self, page: Any, *, direction: int = 1) -> int:
        # Triangular sampling avoids a flat machine-like distribution while
        # remaining bounded enough for deterministic collection progress.
        amount = int(self.rng.triangular(350, 900, 610))
        signed = amount if direction >= 0 else -amount
        await page.mouse.wheel(0, signed)
        await self._pause(0.18, 0.52)
        await self._after_action()
        return signed

    async def scroll_until(
            self, page: Any,
            predicate: Callable[[], bool | Awaitable[bool]],
            *, max_steps: int, direction: int = 1) -> bool:
        if await self._resolve(predicate()):
            return True
        for _ in range(max(0, int(max_steps))):
            await self.scroll_step(page, direction=direction)
            if await self._resolve(predicate()):
                return True
        return False

    @staticmethod
    async def _resolve(value: bool | Awaitable[bool]) -> bool:
        if inspect.isawaitable(value):
            value = await value
        return bool(value)
