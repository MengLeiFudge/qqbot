"""把可核对的原始消息时间放回对应消息，当前处理时间和相隔秒数留在本轮资料。"""

from datetime import datetime
import re

from .history_window import Item, message_id


TIME_SECTION = "[消息时间]\n"
TIME_ROW = re.compile(r"^([^ |]+) \| (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}) \| (-?\d+)$")


def _annotate_message(item: Item, times: dict[str, str]) -> Item:
    mid = message_id(item)
    if mid is None:
        return item
    raw = (item.get("meta") or {}).get("timestamp")
    if not isinstance(raw, str):
        return item
    try:
        sent_at = datetime.fromisoformat(raw).astimezone().isoformat(sep=" ", timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return item
    first, *rest = item["parts"]
    text = first["text"]
    end = text.find(">")
    if end < 0 or " sent_at=" in text[:end]:
        return item
    times[mid] = sent_at
    return {**item, "parts": [{**first, "text": f'{text[:end]} sent_at="{sent_at}"{text[end:]}'}, *rest]}


def place_source_times(items: list[Item]) -> list[Item]:
    """仅在原始时间逐字相等时，缩短动态表的重复列，保留所有时间值。"""
    times: dict[str, str] = {}
    result = [_annotate_message(item, times) for item in items]
    for index, item in enumerate(result):
        parts = item.get("parts") or ()
        if item.get("item_type") != "SystemMessageItem" or len(parts) != 1:
            continue
        text = parts[0].get("text", "")
        if not text.startswith(TIME_SECTION) or not text.endswith("\n[/消息时间]"):
            continue
        lines = []
        compacted = False
        for line in text.split("\n"):
            match = TIME_ROW.fullmatch(line)
            if match and times.get(match[1]) == match[2]:
                line = f"{match[1]} | = | {match[3]}"
                compacted = True
            lines.append(line)
        if compacted:
            lines.insert(2, "时间栏的 = 指对应 msg_id 的 sent_at，其余以本行时间为准。")
            result[index] = {**item, "parts": [{**parts[0], "text": "\n".join(lines)}]}
    return result
