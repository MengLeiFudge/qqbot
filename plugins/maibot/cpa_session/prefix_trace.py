"""记录 CPA 实际请求的前缀长度与差异位置，只输出统计数据。"""

from collections import OrderedDict
from hashlib import sha256
import json
from typing import Any


class PrefixTrace:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._last: OrderedDict[str, tuple[bytes, list[tuple[bytes, int]]]] = OrderedDict()

    @staticmethod
    def _encode(value: Any) -> bytes:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def compare(self, key: str, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict) or not isinstance(payload.get("input"), list):
            return None
        encoded = [self._encode(item) for item in payload["input"]]
        current = [(sha256(item).digest(), len(item)) for item in encoded]
        tools = sha256(self._encode(payload.get("tools"))).digest()
        previous = self._last.pop(key, None)
        self._last[key] = tools, current
        if len(self._last) > self._limit:
            self._last.popitem(last=False)
        if previous is None:
            return None

        previous_tools, previous_input = previous
        common_count = 0
        common_bytes = 0
        for before, after in zip(previous_input, current):
            if before != after:
                break
            common_count += 1
            common_bytes += after[1]
        next_item = payload["input"][common_count] if common_count < len(current) else {}
        return {
            "tools_changed": tools != previous_tools,
            "equal_input_items": common_count,
            "common_input_bytes_at_item_boundary": common_bytes,
            "input_item_bytes": sum(size for _, size in current),
            "first_changed_item_type": next_item.get("type") or next_item.get("role"),
        }

    def clear(self) -> None:
        self._last.clear()
