"""在 Planner 的稳定聊天锚点之间恢复有协议或发送凭据的旧历史。"""

from collections import Counter, OrderedDict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from html import unescape
from itertools import pairwise
import json
from math import isfinite
import re
from typing import Any

from .history_window import MAX_WINDOWS, TOOL_ITEMS, Item, message_id

MAX_HISTORY_BYTES = 1024 * 1024
MAX_RECEIPTS = 1024
MAX_SEND_DELAY_SECONDS = 120
CHAT_ID = re.compile(r'\bchat_id="([^"]+)"')
CALL_ITEMS = {"FunctionCallItem", "FunctionCallOutputItem"}
HISTORICAL_TOOL_NOTE = "历史聊天消息之间的工具调用已完成。旧结果只记录当时的状态，需要当前证据时重新核实。"


@dataclass(slots=True)
class Gap:
    anchors: tuple[bytes, bytes]
    items: list[Item]


@dataclass(slots=True)
class PlannerFrame:
    gaps: dict[tuple[str, str], Gap]
    assistant_counts: Counter[bytes]
    tool_schemas: dict[str, bytes]


def _chat_id(item: Item, session: str) -> str | None:
    mid = message_id(item)
    if not mid or mid.startswith(("optimized_tool_history:", "focus_switch:", "mid_term_memory:")):
        return None
    header = item["parts"][0]["text"].partition(">")[0]
    stream = CHAT_ID.search(header)
    return mid if stream is None or unescape(stream[1]) == session else None


def _timestamp(item: Item) -> float | None:
    value = (item.get("meta") or {}).get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _turn(item: Item) -> str | None:
    return (item.get("meta") or {}).get("logical_turn_id")


def _assistant_text(item: Item) -> str:
    parts = item.get("parts") or ()
    if item.get("item_type") != "AssistantMessageItem" or not parts or any(p.get("type") != "text" for p in parts):
        return ""
    return "\n".join(p["text"] for p in parts).strip()


def _standalone_assistant(block: list[Item], tool_turns: set[str | None]) -> Item | None:
    """纯推理前导可与正文分开，带任何调用或回执的轮次只按完整工具块处理。"""
    assistant = block[-1]
    turn = _turn(assistant)
    if not _assistant_text(assistant) or turn in tool_turns:
        return None
    if any(item.get("item_type") != "ReasoningItem" or _turn(item) != turn for item in block[:-1]):
        return None
    return assistant


def _anchor(item: Item) -> bytes:
    payload = (item["parts"], (item.get("meta") or {}).get("timestamp"))
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).digest()


def _call_id(item: Item) -> str | None:
    if item.get("item_type") == "FunctionCallItem":
        return item["tool_call"].get("call_id")
    if item.get("item_type") == "FunctionCallOutputItem":
        return item.get("call_id")
    return None


def _completed_calls(block: list[Item], allowed: set[str]) -> set[str]:
    """只接收同一逻辑轮次内完整、顺序正确的调用与回执。"""
    turn = _turn(block[0])
    if not turn:
        return set()
    calls: set[str] = set()
    pending: dict[str, str] = {}
    observed_result = False
    for item in block:
        if _turn(item) != turn:
            return set()
        kind = item.get("item_type")
        if kind == "FunctionCallItem":
            call = item["tool_call"]
            name = call.get("func_name")
            cid = call.get("call_id")
            # 搜索结果可能列出本轮已撤销的工具，不能只核对 tool_search 自身。
            if not cid or cid in calls or name not in allowed or name == "tool_search" or observed_result:
                return set()
            calls.add(cid)
            pending[cid] = name
        elif kind == "FunctionCallOutputItem":
            cid = item.get("call_id")
            if cid not in pending or pending.pop(cid) != item.get("tool_name"):
                return set()
            observed_result = True
        elif calls or kind not in {"ReasoningItem", "AssistantMessageItem"}:
            return set()
    return calls if not pending else set()


class PlannerHistory:
    def __init__(self) -> None:
        self._frames: OrderedDict[str, PlannerFrame] = OrderedDict()
        self._receipts: OrderedDict[tuple[str, str], tuple[bytes, float]] = OrderedDict()

    def record_sent(self, message: dict[str, Any]) -> None:
        """只从真实发送成功后的 Hook 载荷记录纯文本回执。"""
        session, mid = message.get("session_id"), message.get("message_id")
        parts = message.get("raw_message")
        if message.get("platform") != "qq" or not session or not mid or not isinstance(parts, list):
            return
        if any(not isinstance(p, dict) or p.get("type") not in {"text", "reply"} for p in parts):
            return
        fragments = [p.get("data") for p in parts if p.get("type") == "text"]
        if not all(isinstance(fragment, str) for fragment in fragments):
            return
        text = "".join(fragments).strip()
        try:
            stamp = float(message.get("timestamp", ""))
        except (TypeError, ValueError):
            return
        if not text or not isfinite(stamp):
            return
        key = session, mid
        self._receipts[key] = sha256(text.encode("utf-8")).digest(), stamp
        self._receipts.move_to_end(key)
        if len(self._receipts) > MAX_RECEIPTS:
            self._receipts.popitem(last=False)

    def _was_sent(self, session: str, item: Item, text: str, left: Item, right: Item, present: Collection[str]) -> bool:
        start, at, end = _timestamp(left), _timestamp(item), _timestamp(right)
        if start is None or at is None or end is None or not start <= at <= end:
            return False
        digest = sha256(text.encode("utf-8")).digest()
        candidates = [
            mid for (stream, mid), (fingerprint, stamp) in self._receipts.items()
            if stream == session and fingerprint == digest and at <= stamp <= min(end, at + MAX_SEND_DELAY_SECONDS)
        ]
        return len(candidates) == 1 and candidates[0] not in present

    def prepare(self, session: str, items: list[Item], tool_options: list[dict[str, Any]], *, contiguous: bool) -> tuple[list[Item], bool]:
        """修补仍在同一窗口内的空隙，只移动已存在的唯一助手项或补回有凭据的条目。"""
        previous = self._frames.pop(session, None) if contiguous else None
        schemas = {
            name: sha256(json.dumps(entry, ensure_ascii=False, sort_keys=True).encode("utf-8")).digest()
            for entry in tool_options if (name := entry.get("function", {}).get("name"))
        }
        allowed = set(schemas)
        still_allowed = {name for name, schema in schemas.items() if previous and previous.tool_schemas.get(name) == schema}
        chat = [(index, mid) for index, item in enumerate(items) if (mid := _chat_id(item, session))]
        present = Counter(mid for _, mid in chat)
        assistants = Counter(text for item in items if (text := _assistant_text(item)))
        tool_turns = {_turn(item) for item in items if item.get("item_type") in CALL_ITEMS}
        existing_calls = {cid for item in items if (cid := _call_id(item))}
        prelude = {
            text: index for index, item in enumerate(items[:chat[0][0]])
            if (text := _assistant_text(item)) and assistants[text] == 1
            and (index == 0 or items[index - 1].get("item_type") not in TOOL_ITEMS)
            and items[index + 1].get("item_type") not in TOOL_ITEMS
            and _turn(item) not in tool_turns
        } if chat else {}
        anchors: dict[int, bytes] = {}
        insertions: dict[int, list[Item]] = {}
        moved: set[int] = set()
        gaps: dict[tuple[str, str], Gap] = {}
        restored_tools = False
        stored_bytes = 0
        for (start, left), (end, right) in pairwise(chat):
            if present[left] != 1 or present[right] != 1:
                continue
            key = left, right
            block = items[start + 1:end]
            old = previous.gaps.get(key) if previous else None
            if not block and old is None:
                continue
            for index in (start, end):
                if index not in anchors:
                    anchors[index] = _anchor(items[index])
            bounds = anchors[start], anchors[end]
            if not block and old and old.anchors == bounds:
                text = _assistant_text(old.items[0]) if len(old.items) == 1 else ""
                unique = bool(text and previous.assistant_counts[sha256(text.encode("utf-8")).digest()] == 1)
                calls = _completed_calls(old.items, still_allowed)
                if unique and text in prelude:
                    index = prelude[text]
                    source = old.items[0]
                    candidate = items[index]
                    if (
                        index not in moved
                        and source["meta"]["item_id"] == candidate["meta"]["item_id"]
                        and source["parts"] == candidate["parts"]
                        and source.get("phase") == candidate.get("phase")
                    ):
                        moved.add(index)
                        block = [candidate]
                elif calls and not calls & existing_calls:
                    existing_calls.update(calls)
                    restored_tools = True
                    block = old.items
                elif unique and not assistants[text] and _turn(old.items[0]) not in tool_turns and self._was_sent(
                    session, old.items[0], text, items[start], items[end], present.keys(),
                ):
                    block = old.items
                    assistants[text] += 1
                if block:
                    insertions[end] = block
            if not block:
                continue
            standalone = _standalone_assistant(block, tool_turns)
            saved = [standalone] if standalone is not None else block if _completed_calls(block, allowed) else []
            if saved:
                size = len(json.dumps(saved, ensure_ascii=False).encode("utf-8"))
                if stored_bytes + size <= MAX_HISTORY_BYTES:
                    gaps[key] = Gap(bounds, saved)
                    stored_bytes += size
        counts = Counter({sha256(text.encode("utf-8")).digest(): count for text, count in assistants.items()})
        self._frames[session] = PlannerFrame(gaps, counts, schemas)
        self._frames.move_to_end(session)
        if len(self._frames) > MAX_WINDOWS:
            self._frames.popitem(last=False)
        if not insertions:
            return items, False
        return [part for i, item in enumerate(items) if i not in moved for part in (*insertions.get(i, ()), item)], restored_tools

    def clear(self) -> None:
        self._frames.clear()
        self._receipts.clear()
