"""按批次补回刚滑出原生窗口的同会话聊天历史。"""

from collections import OrderedDict
import re
from typing import Any


BATCH_MESSAGES = 32
MAX_WINDOWS = 24
MAX_WINDOW_BYTES = 8 * 1024 * 1024
MESSAGE_ID = re.compile(r'^<message msg_id="(-?[0-9]+)"(?: |>)')

Item = dict[str, Any]
Entry = tuple[str | None, Item]
WindowKey = tuple[str, bool]


def message_id(item: Item) -> str | None:
    if item.get("item_type") != "UserMessageItem":
        return None
    parts = item.get("parts") or ()
    text = parts[0].get("text", "") if parts else ""
    match = MESSAGE_ID.match(text)
    return match[1] if match else None


def _item_bytes(item: Item) -> int:
    return sum(
        len(value.encode("utf-8")) if isinstance(value, str) else 0
        for part in item.get("parts", ())
        for value in part.values()
    )


def _same_assistant_text(left: Entry, right: Entry) -> bool:
    return left[0] is right[0] is None and left[1].get("parts") == right[1].get("parts")


class HistoryWindows:
    def __init__(self) -> None:
        self._windows: OrderedDict[WindowKey, list[Entry]] = OrderedDict()

    def retain(self, key: WindowKey, items: list[Item]) -> list[Item]:
        """保留当前请求原顺序，按历史 ID 对齐后补入该批次缺失的更早聊天。"""
        replyer = key[1]
        previous = self._windows.pop(key, [])
        chat = [(index, mid, item) for index, item in enumerate(items) if (mid := message_id(item))]
        if not chat:
            return items

        first, anchor, _ = chat[0]
        chat_ids = {mid for _, mid, _ in chat}
        entries: list[Entry]
        current_anchor = 0
        if replyer:
            # Replyer 的原生 Assistant 项是已送出的正文，保留与相邻发言的顺序。
            while first and items[first - 1].get("item_type") == "AssistantMessageItem":
                first -= 1
            entries = []
            for item in items[first:]:
                mid = message_id(item)
                if mid == anchor:
                    current_anchor = len(entries)
                if mid or item.get("item_type") == "AssistantMessageItem":
                    entries.append((mid, item))
        else:
            entries = [(mid, item) for _, mid, item in chat]

        older: list[Entry] = []
        overlap = next((index for index, (mid, _) in enumerate(previous) if mid == anchor), None)
        if overlap is not None:
            for entry in reversed(entries[:current_anchor]):
                if not overlap or not _same_assistant_text(entry, previous[overlap - 1]):
                    overlap = 0
                    break
                overlap -= 1
            older = [(mid, item) for mid, item in previous[:overlap] if mid not in chat_ids]
            batch = sum(mid is not None for mid, _ in older) // BATCH_MESSAGES
            if batch:
                remaining = batch * BATCH_MESSAGES
                for index, (mid, _) in enumerate(older):
                    remaining -= mid is not None
                    if remaining == 0:
                        older = older[index + 1:]
                        break

        # 大图轮次仍完整发送原生输入，放弃额外保留的历史批次。
        current_bytes = sum(_item_bytes(item) for _, item in entries)
        if current_bytes > MAX_WINDOW_BYTES:
            return items
        if sum(_item_bytes(item) for _, item in older) > MAX_WINDOW_BYTES - current_bytes:
            older = []
        self._windows[key] = older + entries
        if len(self._windows) > MAX_WINDOWS:
            self._windows.popitem(last=False)
        if older:
            return [*items[:first], *(item for _, item in older), *items[first:]]
        return items

    def clear(self) -> None:
        self._windows.clear()
