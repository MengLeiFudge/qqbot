from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time


@dataclass(frozen=True, slots=True)
class GroupMessageMeta:
    """群消息协调所需的轻量元数据，不保存消息正文。"""

    session_id: str
    group_id: str
    message_id: str
    real_seq: str
    sender_id: str
    at_targets: tuple[str, ...]
    quoted_id: str
    quoted_sender_id: str
    quoted_is_self: bool
    addressed_other_bot: bool
    bot_chatter_blocked: bool
    received_at: float


def extract_at_and_reply(message: Mapping[str, object]) -> tuple[tuple[str, ...], str]:
    """提取消息中的全部 QQ @ 目标和被引用消息 ID。"""

    raw_message = message.get("raw_message")
    at_targets: list[str] = []
    quoted_id = ""
    if not isinstance(raw_message, list):
        return (), ""
    for segment in raw_message:
        if not isinstance(segment, Mapping):
            continue
        kind = segment.get("type")
        data = segment.get("data")
        if kind == "at" and isinstance(data, Mapping):
            target = str(data.get("target_user_id") or "").strip()
            if target and target not in at_targets:
                at_targets.append(target)
        elif kind == "reply" and not quoted_id:
            if isinstance(data, Mapping):
                quoted_id = str(data.get("target_message_id") or "").strip()
            elif data is not None:
                quoted_id = str(data).strip()
    return tuple(at_targets), quoted_id


def parse_reply_tool_target(output_items: object) -> str:
    """从 Planner 输出中提取 reply 工具的目标 msg_id。"""

    if not isinstance(output_items, list):
        return ""
    for item in output_items:
        if not isinstance(item, Mapping) or item.get("item_type") != "FunctionCallItem":
            continue
        tool_call = item.get("tool_call")
        if not isinstance(tool_call, Mapping) or tool_call.get("func_name") != "reply":
            continue
        args = tool_call.get("args")
        if isinstance(args, Mapping):
            return str(args.get("msg_id") or "").strip()
    return ""


def has_reply_tool_call(output_items: object) -> bool:
    """判断 Planner 本轮输出是否包含原生 reply 工具调用。"""

    if not isinstance(output_items, list):
        return False
    for item in output_items:
        if not isinstance(item, Mapping) or item.get("item_type") != "FunctionCallItem":
            continue
        tool_call = item.get("tool_call")
        if isinstance(tool_call, Mapping) and tool_call.get("func_name") == "reply":
            return True
    return False


class GroupChatCoordinator:
    """维护跨实例群聊防乱插话与防多机重复回复的状态和 SQLite 仲裁。"""

    def __init__(self) -> None:
        self._msg_meta: OrderedDict[tuple[str, str], GroupMessageMeta] = OrderedDict()
        self._session_groups: OrderedDict[str, str] = OrderedDict()
        self._self_sent_ids: dict[str, deque[str]] = {}
        self._last_direct_sender: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._last_direct_call_at: OrderedDict[str, float] = OrderedDict()
        self._last_self_reply_at: OrderedDict[str, float] = OrderedDict()

    def clear(self) -> None:
        self._msg_meta.clear()
        self._session_groups.clear()
        self._self_sent_ids.clear()
        self._last_direct_sender.clear()
        self._last_direct_call_at.clear()
        self._last_self_reply_at.clear()

    def remember_session_group(self, session_id: str, group_id: str) -> None:
        if session_id and group_id:
            self._session_groups[session_id] = group_id
            self._session_groups.move_to_end(session_id)
            while len(self._session_groups) > 1024:
                self._session_groups.popitem(last=False)

    def get_session_group(self, session_id: str) -> str:
        return self._session_groups.get(session_id, "")

    def remember_meta(self, meta: GroupMessageMeta) -> None:
        key = (meta.session_id, meta.message_id)
        self._msg_meta[key] = meta
        self._msg_meta.move_to_end(key)
        while len(self._msg_meta) > 4096:
            self._msg_meta.popitem(last=False)

    def get_meta(self, session_id: str, message_id: str) -> GroupMessageMeta | None:
        return self._msg_meta.get((session_id, message_id))

    def record_self_sent(self, session_id: str, message_id: str, now: float) -> None:
        if session_id and message_id:
            bucket = self._self_sent_ids.setdefault(session_id, deque(maxlen=512))
            if message_id not in bucket:
                bucket.append(message_id)
        if session_id:
            self._last_self_reply_at[session_id] = now
            self._last_self_reply_at.move_to_end(session_id)
            while len(self._last_self_reply_at) > 1024:
                self._last_self_reply_at.popitem(last=False)

    def is_self_sent(self, session_id: str, message_id: str) -> bool:
        bucket = self._self_sent_ids.get(session_id)
        return bool(bucket and message_id in bucket)

    def record_direct_call(self, session_id: str, sender_id: str, now: float) -> None:
        if session_id and sender_id:
            key = (session_id, sender_id)
            self._last_direct_sender[key] = now
            self._last_direct_sender.move_to_end(key)
            while len(self._last_direct_sender) > 4096:
                self._last_direct_sender.popitem(last=False)
        if session_id:
            self._last_direct_call_at[session_id] = now
            self._last_direct_call_at.move_to_end(session_id)
            while len(self._last_direct_call_at) > 1024:
                self._last_direct_call_at.popitem(last=False)

    def has_recent_direct_from_sender(self, session_id: str, sender_id: str, now: float, window_seconds: float) -> bool:
        if window_seconds <= 0 or not session_id or not sender_id:
            return False
        ts = self._last_direct_sender.get((session_id, sender_id), 0.0)
        return ts > 0 and (now - ts) <= window_seconds

    def should_block_self_followup(self, session_id: str, now: float, cooldown_seconds: float) -> bool:
        if cooldown_seconds <= 0 or not session_id:
            return False
        last_self = self._last_self_reply_at.get(session_id, 0.0)
        if last_self <= 0 or (now - last_self) >= cooldown_seconds:
            return False
        return self._last_direct_call_at.get(session_id, 0.0) <= last_self

    @staticmethod
    def prepare_tables(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            create table if not exists group_chat_reply_claims (
                source text not null,
                group_id text not null,
                message_id text not null,
                account_id text not null,
                claimed_at real not null,
                primary key (source, group_id, message_id)
            ) without rowid
            """
        )
        conn.execute(
            """
            create table if not exists group_chat_activity (
                group_id text primary key,
                last_account_id text not null,
                last_reply_at real not null
            ) without rowid
            """
        )
        conn.execute(
            """
            create table if not exists group_bot_chatter (
                group_id text primary key,
                last_account_id text not null,
                last_chatter_at real not null
            ) without rowid
            """
        )

    @staticmethod
    def can_bot_chatter(database: Path, group_id: str, cooldown_seconds: float, now: float) -> bool:
        if cooldown_seconds <= 0:
            return True
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            row = conn.execute(
                "select last_chatter_at from group_bot_chatter where group_id = ?",
                (group_id,),
            ).fetchone()
        return row is None or (now - float(row[0])) >= cooldown_seconds

    @staticmethod
    def claim_bot_chatter(
        database: Path,
        group_id: str,
        account_id: str,
        cooldown_seconds: float,
        now: float,
    ) -> bool:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as conn:
            conn.execute("begin immediate")
            try:
                row = conn.execute(
                    "select last_chatter_at from group_bot_chatter where group_id = ?",
                    (group_id,),
                ).fetchone()
                if cooldown_seconds > 0 and row is not None and (now - float(row[0])) < cooldown_seconds:
                    conn.rollback()
                    return False
                conn.execute(
                    """
                    insert into group_bot_chatter (group_id, last_account_id, last_chatter_at)
                    values (?, ?, ?)
                    on conflict (group_id) do update set
                        last_account_id = excluded.last_account_id,
                        last_chatter_at = excluded.last_chatter_at
                    """,
                    (group_id, account_id, now),
                )
                conn.execute(
                    """
                    insert into group_chat_activity (group_id, last_account_id, last_reply_at)
                    values (?, ?, ?)
                    on conflict (group_id) do update set
                        last_account_id = excluded.last_account_id,
                        last_reply_at = excluded.last_reply_at
                    """,
                    (group_id, account_id, now),
                )
                conn.commit()
                return True
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def touch_group_activity(database: Path, group_id: str, account_id: str, now: float) -> None:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as conn:
            conn.execute("begin immediate")
            try:
                conn.execute(
                    """
                    insert into group_chat_activity (group_id, last_account_id, last_reply_at)
                    values (?, ?, ?)
                    on conflict (group_id) do update set
                        last_account_id = excluded.last_account_id,
                        last_reply_at = excluded.last_reply_at
                    """,
                    (group_id, account_id, now),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def claim_ambient_reply(
        database: Path,
        *,
        source: str,
        group_id: str,
        message_id: str,
        account_id: str,
        ambient_cooldown_seconds: float,
        now: float,
    ) -> tuple[bool, str]:
        """原子抢占群聊普通自由插话资格：同消息唯一 + 同群短时冷却。"""

        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as conn:
            conn.execute("begin immediate")
            try:
                conn.execute("delete from group_chat_reply_claims where claimed_at < ?", (now - 86400.0,))
                activity = conn.execute(
                    "select last_account_id, last_reply_at from group_chat_activity where group_id = ?",
                    (group_id,),
                ).fetchone()
                if ambient_cooldown_seconds > 0 and activity is not None:
                    last_acc, last_at = str(activity[0]), float(activity[1])
                    if (now - last_at) < ambient_cooldown_seconds:
                        conn.rollback()
                        return False, f"群聊冷却中(last={last_acc})"
                if source and message_id:
                    res = conn.execute(
                        """
                        insert into group_chat_reply_claims (source, group_id, message_id, account_id, claimed_at)
                        values (?, ?, ?, ?, ?)
                        on conflict (source, group_id, message_id) do nothing
                        """,
                        (source, group_id, message_id, account_id, now),
                    )
                    if res.rowcount != 1:
                        conn.rollback()
                        return False, "该消息已由其他机器人认领回复"
                conn.execute(
                    """
                    insert into group_chat_activity (group_id, last_account_id, last_reply_at)
                    values (?, ?, ?)
                    on conflict (group_id) do update set
                        last_account_id = excluded.last_account_id,
                        last_reply_at = excluded.last_reply_at
                    """,
                    (group_id, account_id, now),
                )
                conn.commit()
                return True, "ok"
            except BaseException:
                conn.rollback()
                raise
