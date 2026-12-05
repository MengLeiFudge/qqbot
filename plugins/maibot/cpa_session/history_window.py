"""把同一会话向模型发送过的聊天历史按批次保留。"""

from collections import OrderedDict
from dataclasses import dataclass
import re
from typing import Any


BATCH_MESSAGES = 96
MAX_WINDOWS = 24
MAX_WINDOW_BYTES = 12 * 1024 * 1024
MAX_TOTAL_BYTES = 96 * 1024 * 1024
MESSAGE_ID = re.compile(r'^<message msg_id="([^"<>]+)"(?: |>)')
DEFERRED_TOOLS_REMINDER = "<system-reminder>\n以下工具当前未直接暴露给你，但可以通过 tool_search 工具发现并在后续轮次中使用：\n"
TOOL_ITEMS = {"ReasoningItem", "FunctionCallItem", "FunctionCallOutputItem"}
HISTORY_ITEM_TYPES = TOOL_ITEMS | {"AssistantMessageItem"}
TEXT_ROLES = {"UserMessageItem", "SystemMessageItem"}

Item = dict[str, Any]
Entry = tuple[str | None, Item]
WindowKey = tuple[str, bool]


@dataclass(slots=True)
class Window:
    rules: tuple[list[dict[str, Any]], ...]
    history: list[Entry]
    transition: str
    size_bytes: int


def message_id(item: Item) -> str | None:
    if item.get("item_type") != "UserMessageItem":
        return None
    parts = item.get("parts") or ()
    text = parts[0].get("text", "") if parts else ""
    match = MESSAGE_ID.match(text)
    if not match or match[1].startswith("tool_result:"):
        return None
    return match[1]


def _header_end(items: list[Item], static_rules: tuple[str, ...]) -> int:
    if not items or items[0].get("item_type") != "SystemMessageItem":
        return 0
    first = 1
    while first < len(items) and items[first].get("item_type") == "SystemMessageItem":
        if (items[first].get("meta") or {}).get("item_id") not in static_rules:
            break
        first += 1
    return first


def order_request(items: list[Item], *, replyer: bool, static_rules: tuple[str, ...]) -> list[Item]:
    """固定规则在历史之前，Replyer 的本轮参考放在真实聊天之后。"""
    first = _header_end(items, static_rules)
    if not first:
        return items
    body = items[first:]
    if replyer:
        if any(item.get("item_type") in TOOL_ITEMS for item in body):
            return items
        history = []
        references = []
        for item in body:
            target = history if message_id(item) or item.get("item_type") == "AssistantMessageItem" else references
            target.append(item)
        return [*items[:first], *history, *references]

    for index, item in enumerate(body):
        parts = item.get("parts") or ()
        if item.get("item_type") != "UserMessageItem" or len(parts) != 1:
            continue
        text = parts[0].get("text", "")
        if text.startswith(DEFERRED_TOOLS_REMINDER) and text.endswith("\n</system-reminder>"):
            # 使用本轮原生清单，工具启停或授权变化立即生效。
            return [*items[:first], item, *body[:index], *body[index + 1:]]
    return items


def compact_tail(items: list[Item]) -> list[Item]:
    """合并历史后相邻且同角色的纯文本补充，不重排工具结果或混合媒体。"""
    tail_start = 0
    for index, item in enumerate(items):
        if message_id(item) or item.get("item_type") in HISTORY_ITEM_TYPES:
            tail_start = index + 1
    if not tail_start or len(items) - tail_start < 2:
        return items
    result = items[:tail_start]
    pending: list[Item] = []

    def flush() -> None:
        if len(pending) > 1:
            text = "\n\n".join(part["text"] for item in pending for part in item["parts"])
            result.append({**pending[0], "parts": [{"type": "text", "text": text}]})
        else:
            result.extend(pending)
        pending.clear()

    for item in items[tail_start:]:
        parts = item.get("parts") or ()
        role = item.get("item_type")
        if role not in TEXT_ROLES or not parts or any(part.get("type") != "text" for part in parts):
            flush()
            result.append(item)
            continue
        if pending and pending[-1].get("item_type") != role:
            flush()
        pending.append(item)
    flush()
    return result


def _item_bytes(item: Item) -> int:
    total = 0
    for part in item.get("parts", ()):
        for value in part.values():
            if isinstance(value, str):
                total += len(value) if value.isascii() else len(value.encode("utf-8"))
            elif isinstance(value, dict) and value.get("type") == "omitted_binary":
                # 归档回放仍按实际媒体长度执行同样的内存边界。
                total += value.get("size_bytes", 0)
    return total


def _same_entry(left: Entry, right: Entry) -> bool:
    a, b = left[1], right[1]
    return (
        left[0] == right[0]
        and a.get("item_type") == b.get("item_type")
        and a.get("parts") == b.get("parts")
        and a.get("phase") == b.get("phase")
    )


class HistoryWindows:
    def __init__(self) -> None:
        self._windows: OrderedDict[WindowKey, Window] = OrderedDict()

    def retain(self, key: WindowKey, items: list[Item], *, static_rules: tuple[str, ...] = ()) -> list[Item]:
        """窗口起点只按批次移动。前缀遇到修订或失去交集时从本轮原生输入重新开始。"""
        replyer = key[1]
        previous = self._windows.pop(key, None)
        chat = [(index, mid, item) for index, item in enumerate(items) if (mid := message_id(item))]
        if not chat:
            return items

        first, anchor, _ = chat[0]
        if replyer:
            while first and items[first - 1].get("item_type") == "AssistantMessageItem":
                first -= 1
            current = [
                (mid, item) for item in items[first:]
                if (mid := message_id(item)) or item.get("item_type") == "AssistantMessageItem"
            ]
        else:
            current = [(mid, item) for _, mid, item in chat]
        current_anchor = next(i for i, (mid, _) in enumerate(current) if mid == anchor)
        rules = tuple(item.get("parts", []) for item in items[:_header_end(items, static_rules)])
        current_bytes = sum(_item_bytes(item) for _, item in current)
        if current_bytes > MAX_WINDOW_BYTES:
            return items

        transition = "initial"
        older: list[Entry] = []
        if previous is not None:
            transition = "rules_changed"
            if previous.rules == rules:
                older, transition = self._retained_prefix(previous.history, current, anchor, current_anchor)
        older_bytes = sum(_item_bytes(item) for _, item in older)
        if older_bytes + current_bytes > MAX_WINDOW_BYTES:
            older, older_bytes, transition = [], 0, "byte_limit"
        self._windows[key] = Window(rules, older + current, transition, older_bytes + current_bytes)
        total_bytes = sum(window.size_bytes for window in self._windows.values())
        while len(self._windows) > MAX_WINDOWS or total_bytes > MAX_TOTAL_BYTES:
            _, expired = self._windows.popitem(last=False)
            total_bytes -= expired.size_bytes
        if older:
            return [*items[:first], *(item for _, item in older), *items[first:]]
        return items

    @staticmethod
    def _retained_prefix(
        previous: list[Entry], current: list[Entry], anchor: str, current_anchor: int,
    ) -> tuple[list[Entry], str]:
        overlap = next((i for i, (mid, _) in enumerate(previous) if mid == anchor), None)
        if overlap is None:
            return [], "no_overlap"
        start = overlap - current_anchor
        if start < 0 or len(previous) - start > len(current):
            return [], "history_changed"
        if not all(_same_entry(a, b) for a, b in zip(previous[start:], current)):
            return [], "history_changed"

        batches = sum(mid is not None for mid, _ in previous[:start]) // BATCH_MESSAGES
        if not batches:
            return previous[:start], "append"
        remaining = batches * BATCH_MESSAGES
        for index, (mid, _) in enumerate(previous[:start]):
            remaining -= mid is not None
            if remaining == 0:
                return previous[index + 1:start], "batch"
        return [], "history_changed"

    def transition(self, key: WindowKey) -> str:
        window = self._windows.get(key)
        return window.transition if window is not None else "native_only"

    def clear(self) -> None:
        self._windows.clear()
