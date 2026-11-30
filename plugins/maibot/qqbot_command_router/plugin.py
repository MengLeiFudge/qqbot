from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from typing import ClassVar

import asyncio
import sqlite3
import time

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder
from qqbot_common.message_facts import leading_mention_targets

from .chat_guard import (
    GroupChatCoordinator,
    GroupMessageMeta,
    extract_at_and_reply,
    has_reply_tool_call,
    parse_reply_tool_target,
)


class PluginSection(PluginConfigBase):
    enabled: bool = Field(default=False)
    config_version: str = Field(default="0.1.0")


class RoutingSection(PluginConfigBase):
    account_ids: list[str] = Field(default_factory=list, description="参与群固定指令认领与群聊协调的账号")
    database_path: str = Field(default="", description="所有参与账号共用的本机 SQLite 文件绝对路径")


class ChatGuardSection(PluginConfigBase):
    enabled: bool = Field(default=True, description="启用群聊防乱插话、防互回与多机防撞仲裁")
    ambient_cooldown_seconds: float = Field(default=35.0, ge=0.0, le=600.0, description="同群任一机器人回复后其他自由插话的冷却秒数")
    self_followup_cooldown_seconds: float = Field(default=45.0, ge=0.0, le=600.0, description="本机群聊回复后无新直接呼叫时的连环插话冷却秒数")
    bot_chatter_cooldown_seconds: float = Field(default=600.0, ge=0.0, le=3600.0, description="同群姐妹机器人之间明确艾特互动的共享冷却秒数")
    direct_followup_window_seconds: float = Field(default=30.0, ge=0.0, le=300.0, description="同一群友刚直接呼叫本机后的连续补充宽限秒数")


class CommandRouterConfig(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)
    routing: RoutingSection = Field(default_factory=RoutingSection)
    chat_guard: ChatGuardSection = Field(default_factory=ChatGuardSection)


class QQBotCommandRouterPlugin(MaiBotPlugin):
    config_model: ClassVar[type[PluginConfigBase] | None] = CommandRouterConfig
    _database: Path | None = None

    def __init__(self) -> None:
        super().__init__()
        self._chat_guard = GroupChatCoordinator()

    async def on_load(self) -> None:
        self._database = None
        self._chat_guard.clear()
        if not self.config.plugin.enabled:
            return
        routing = self.config.routing
        if not routing.account_ids or not all(qq.isascii() and qq.isdecimal() for qq in routing.account_ids):
            raise ValueError("routing.account_ids 必须包含参与认领的 QQ 号")
        database = Path(routing.database_path).expanduser()
        if not database.is_absolute():
            raise ValueError("routing.database_path 必须是本机数据库文件的绝对路径")
        await asyncio.to_thread(self._prepare_database, database)
        self._database = database
        self.ctx.logger.info(
            "QQBot 固定指令认领与群聊协调已就绪，参与账号数=%s，数据库=%s，群聊守卫=%s",
            len(set(routing.account_ids)),
            database,
            self.config.chat_guard.enabled,
        )

    async def on_unload(self) -> None:
        self._database = None
        self._chat_guard.clear()

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        del config_data, version
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            await self.on_load()

    @HookHandler(
        "chat.command.before_execute",
        name="qqbot_claim_group_command",
        description="在执行前认领群固定指令",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=1500,
        error_policy=ErrorPolicy.ABORT,
    )
    async def claim_group_command(
        self,
        message: dict[str, object],
        plugin_id: str,
        **kwargs: object,
    ) -> dict[str, str]:
        del kwargs
        allowed = {"action": "continue"}
        blocked = {"action": "abort"}
        if not self.config.plugin.enabled or not plugin_id.startswith("mlj.qqbot-") or message.get("platform") != "qq":
            return allowed
        info = message.get("message_info")
        group = info.get("group_info") if isinstance(info, Mapping) else None
        if not isinstance(group, Mapping):
            return allowed
        group_id = str(group.get("group_id") or "")
        if not group_id:
            return allowed
        extra = info.get("additional_config")
        account_id = str(extra.get("self_id") or "") if isinstance(extra, Mapping) else ""
        accounts = set(self.config.routing.account_ids)
        database = self._database
        if account_id not in accounts or database is None:
            self.ctx.logger.warning("跳过群固定指令，当前账号或认领库未就绪")
            return blocked
        targets = leading_mention_targets(message)
        if targets and account_id not in targets and "all" not in targets:
            return blocked

        seq = str(extra.get("napcat_group_real_seq") or "")
        if seq and seq.isascii() and seq.isdecimal():
            source, message_id = "group", seq
        elif len(accounts) == 1 and message.get("message_id"):
            source, message_id = account_id, str(message["message_id"])
        else:
            self.ctx.logger.warning("跳过群固定指令，缺少可用于认领的消息标识")
            return blocked

        try:
            claimed = await asyncio.to_thread(self._claim, database, source, group_id, message_id, account_id)
        except sqlite3.Error as exc:
            self.ctx.logger.warning("群固定指令认领失败：%s", exc)
            return blocked
        return allowed if claimed else blocked

    @HookHandler(
        "chat.receive.after_process",
        name="qqbot_group_chat_observe",
        description="记录群消息 @/引用对象并清理错位触发标记，保留完整消息内容",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=1500,
        error_policy=ErrorPolicy.SKIP,
    )
    async def observe_group_message(
        self,
        message: object = None,
        **kwargs: object,
    ) -> dict[str, object]:
        if not self.config.plugin.enabled or not self.config.chat_guard.enabled or not isinstance(message, Mapping):
            return {"action": "continue"}
        if message.get("platform") != "qq" or message.get("is_notify"):
            return {"action": "continue"}
        info = message.get("message_info")
        group = info.get("group_info") if isinstance(info, Mapping) else None
        if not isinstance(group, Mapping):
            return {"action": "continue"}
        group_id = str(group.get("group_id") or "").strip()
        session_id = str(message.get("session_id") or "").strip()
        message_id = str(message.get("message_id") or "").strip()
        if not group_id or not session_id or not message_id:
            return {"action": "continue"}

        self._chat_guard.remember_session_group(session_id, group_id)
        user_info = info.get("user_info") if isinstance(info, Mapping) else None
        sender_id = str(user_info.get("user_id") or "").strip() if isinstance(user_info, Mapping) else ""
        extra = info.get("additional_config") if isinstance(info, Mapping) else None
        self_id = str(extra.get("self_id") or "").strip() if isinstance(extra, Mapping) else ""
        if not self_id:
            self_id = str(await self.ctx.config.get("bot.qq_account", "") or "").strip()
        real_seq = str(extra.get("napcat_group_real_seq") or "").strip() if isinstance(extra, Mapping) else ""
        accounts = set(self.config.routing.account_ids)

        at_targets, quoted_id = extract_at_and_reply(message)
        quoted_sender_id, quoted_is_self = await self._resolve_quoted_sender(session_id, quoted_id, self_id)

        now = time.time()
        is_bot_sender = bool(sender_id and sender_id in accounts and sender_id != self_id)
        addressed_other_bot = (
            not is_bot_sender
            and bool(at_targets)
            and any(target in accounts and target != self_id for target in at_targets)
            and self_id not in at_targets
            and "all" not in at_targets
        )

        bot_chatter_blocked = False
        clear_trigger = False
        if is_bot_sender:
            if self_id and self_id in at_targets:
                database = self._database
                if database is not None:
                    try:
                        allowed_chatter = await asyncio.to_thread(
                            self._chat_guard.can_bot_chatter,
                            database,
                            group_id,
                            self.config.chat_guard.bot_chatter_cooldown_seconds,
                            now,
                        )
                    except sqlite3.Error:
                        allowed_chatter = False
                    if not allowed_chatter:
                        clear_trigger = True
                        bot_chatter_blocked = True
            else:
                clear_trigger = True
        elif addressed_other_bot:
            clear_trigger = True

        self._chat_guard.remember_meta(
            GroupMessageMeta(
                session_id=session_id,
                group_id=group_id,
                message_id=message_id,
                real_seq=real_seq,
                sender_id=sender_id,
                at_targets=at_targets,
                quoted_id=quoted_id,
                quoted_sender_id=quoted_sender_id,
                quoted_is_self=quoted_is_self,
                addressed_other_bot=addressed_other_bot,
                bot_chatter_blocked=bot_chatter_blocked,
                received_at=now,
            )
        )

        if not is_bot_sender and sender_id:
            if (self_id and self_id in at_targets) or "all" in at_targets or quoted_is_self:
                self._chat_guard.record_direct_call(session_id, sender_id, now)

        if not clear_trigger:
            return {"action": "continue"}

        updated_message = dict(message)
        updated_message["is_at"] = False
        updated_message["is_mentioned"] = False
        if isinstance(extra, Mapping) and (extra.get("at_bot") or extra.get("is_mentioned")):
            updated_extra = dict(extra)
            updated_extra["at_bot"] = False
            updated_extra["is_mentioned"] = False
            updated_info = dict(info)
            updated_info["additional_config"] = updated_extra
            updated_message["message_info"] = updated_info
        return {
            "action": "continue",
            "modified_kwargs": {**kwargs, "message": updated_message},
        }

    @HookHandler(
        "maisaka.planner.after_response",
        name="qqbot_group_chat_reply_guard",
        description="群聊回复前检查对话对象并跨实例占坑仲裁，防止乱插话和多机抢答",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=2000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def guard_group_reply(
        self,
        output_items: object = None,
        session_id: str = "",
        **kwargs: object,
    ) -> dict[str, object]:
        if (
            not self.config.plugin.enabled
            or not self.config.chat_guard.enabled
            or not session_id
            or not has_reply_tool_call(output_items)
        ):
            return {"action": "continue"}

        group_id = await self._resolve_session_group_id(session_id)
        if not group_id:
            return {"action": "continue"}

        target_msg_id = parse_reply_tool_target(output_items)
        if not target_msg_id:
            return {"action": "continue"}

        meta = await self._resolve_message_meta(session_id, group_id, target_msg_id)
        if meta is None:
            return {"action": "continue"}

        self_id = str(await self.ctx.config.get("bot.qq_account", "") or "").strip()
        accounts = set(self.config.routing.account_ids)
        database = self._database
        if not self_id or self_id not in accounts or database is None:
            return {"action": "continue"}

        now = time.time()
        guard_cfg = self.config.chat_guard

        # 1. 目标是其他姐妹机器人发的消息：仅允许在被明确 @ 且共享冷却到期时偶尔互动
        if meta.sender_id and meta.sender_id in accounts and meta.sender_id != self_id:
            if self_id not in meta.at_targets or meta.bot_chatter_blocked:
                return self._drop_reply(kwargs, session_id, f"目标为姐妹机器人({meta.sender_id})普通发言")
            try:
                claimed_chatter = await asyncio.to_thread(
                    self._chat_guard.claim_bot_chatter,
                    database,
                    group_id,
                    self_id,
                    guard_cfg.bot_chatter_cooldown_seconds,
                    now,
                )
            except sqlite3.Error as exc:
                self.ctx.logger.warning("姐妹互动冷却校验失败：%s", exc)
                claimed_chatter = False
            if not claimed_chatter:
                return self._drop_reply(kwargs, session_id, "姐妹机器人互动处于共享冷却中")
            self._chat_guard.record_self_sent(session_id, "", now)
            return {"action": "continue"}

        # 2. 人类明显只 @ 其他机器人，或只引用了其他机器人的消息且未叫本机
        if meta.addressed_other_bot:
            return self._drop_reply(kwargs, session_id, f"消息仅@其他机器人({','.join(meta.at_targets)})")
        if (
            meta.quoted_sender_id
            and meta.quoted_sender_id in accounts
            and meta.quoted_sender_id != self_id
            and self_id not in meta.at_targets
            and "all" not in meta.at_targets
        ):
            return self._drop_reply(kwargs, session_id, f"消息引用了其他机器人({meta.quoted_sender_id})")

        # 3. 直接呼叫本机（被 @、@全体、引用本机消息，或刚直接叫过本机后的短窗连发）直接放行
        is_direct = (
            self_id in meta.at_targets
            or "all" in meta.at_targets
            or meta.quoted_is_self
            or self._chat_guard.has_recent_direct_from_sender(
                session_id,
                meta.sender_id,
                now,
                guard_cfg.direct_followup_window_seconds,
            )
        )
        if is_direct:
            try:
                await asyncio.to_thread(self._chat_guard.touch_group_activity, database, group_id, self_id, now)
            except sqlite3.Error:
                pass
            self._chat_guard.record_self_sent(session_id, "", now)
            return {"action": "continue"}

        # 4. 群聊非直接呼叫（普通自由插话）：防单机连环插话 + 跨机同消息/同群短时防撞仲裁
        if self._chat_guard.should_block_self_followup(session_id, now, guard_cfg.self_followup_cooldown_seconds):
            return self._drop_reply(kwargs, session_id, "本机群聊刚回复过且无新直接呼叫，停止连环插话")

        if meta.real_seq and meta.real_seq.isascii() and meta.real_seq.isdecimal():
            claim_source, claim_msg_id = "group", meta.real_seq
        else:
            claim_source, claim_msg_id = self_id, meta.message_id

        try:
            claimed, reason = await asyncio.to_thread(
                self._chat_guard.claim_ambient_reply,
                database,
                source=claim_source,
                group_id=group_id,
                message_id=claim_msg_id,
                account_id=self_id,
                ambient_cooldown_seconds=guard_cfg.ambient_cooldown_seconds,
                now=now,
            )
        except sqlite3.Error as exc:
            self.ctx.logger.warning("群聊自由插话仲裁失败：%s", exc)
            return self._drop_reply(kwargs, session_id, "仲裁库暂不可用")

        if not claimed:
            return self._drop_reply(kwargs, session_id, reason)

        self._chat_guard.record_self_sent(session_id, "", now)
        return {"action": "continue"}

    @HookHandler(
        "send_service.after_send",
        name="qqbot_group_chat_record_sent",
        description="记录本机已发出的群消息 ID 以便识别他人引用本机",
        mode=HookMode.OBSERVE,
        order=HookOrder.LATE,
        timeout_ms=1000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def record_sent_group_message(
        self,
        message: object = None,
        sent: bool = False,
        **kwargs: object,
    ) -> None:
        del kwargs
        if not sent or not self.config.plugin.enabled or not isinstance(message, Mapping):
            return None
        if message.get("platform") != "qq":
            return None
        info = message.get("message_info")
        group = info.get("group_info") if isinstance(info, Mapping) else None
        if not isinstance(group, Mapping) or not group.get("group_id"):
            return None
        session_id = str(message.get("session_id") or "").strip()
        message_id = str(message.get("message_id") or "").strip()
        group_id = str(group.get("group_id") or "").strip()
        self._chat_guard.remember_session_group(session_id, group_id)
        now = time.time()
        self._chat_guard.record_self_sent(session_id, message_id, now)
        database = self._database
        self_id = str(await self.ctx.config.get("bot.qq_account", "") or "").strip()
        if database is not None and self_id and group_id:
            try:
                await asyncio.to_thread(self._chat_guard.touch_group_activity, database, group_id, self_id, now)
            except sqlite3.Error:
                pass
        return None

    def _drop_reply(self, kwargs: Mapping[str, object], session_id: str, reason: str) -> dict[str, object]:
        self.ctx.logger.info("群聊守卫已拦截本次回复：session=%s reason=%s", session_id, reason)
        return {
            "action": "continue",
            "modified_kwargs": {**kwargs, "session_id": session_id, "output_items": []},
        }

    async def _resolve_session_group_id(self, session_id: str) -> str:
        cached = self._chat_guard.get_session_group(session_id)
        if cached:
            return cached
        try:
            async with asyncio.timeout(0.5):
                streams = await self.ctx.chat.get_group_streams(platform="qq")
        except Exception:
            return ""
        if isinstance(streams, list):
            for stream in streams:
                if isinstance(stream, Mapping) and str(stream.get("stream_id") or "") == session_id:
                    group_id = str(stream.get("group_id") or "").strip()
                    if group_id:
                        self._chat_guard.remember_session_group(session_id, group_id)
                        return group_id
        return ""

    async def _resolve_quoted_sender(self, session_id: str, quoted_id: str, self_id: str) -> tuple[str, bool]:
        if not quoted_id:
            return "", False
        if self._chat_guard.is_self_sent(session_id, quoted_id):
            return self_id, True
        cached = self._chat_guard.get_meta(session_id, quoted_id)
        if cached is not None:
            return cached.sender_id, bool(self_id and cached.sender_id == self_id)
        try:
            async with asyncio.timeout(0.5):
                quoted = await self.ctx.message.get_by_id(quoted_id, chat_id=session_id, include_binary_data=False)
        except Exception:
            return "", False
        if not isinstance(quoted, Mapping):
            return "", False
        info = quoted.get("message_info")
        user_info = info.get("user_info") if isinstance(info, Mapping) else None
        sender_id = str(user_info.get("user_id") or "").strip() if isinstance(user_info, Mapping) else ""
        return sender_id, bool(self_id and sender_id == self_id)

    async def _resolve_message_meta(self, session_id: str, group_id: str, message_id: str) -> GroupMessageMeta | None:
        cached = self._chat_guard.get_meta(session_id, message_id)
        if cached is not None:
            return cached
        try:
            async with asyncio.timeout(0.5):
                raw = await self.ctx.message.get_by_id(message_id, chat_id=session_id, include_binary_data=False)
        except Exception:
            return None
        if not isinstance(raw, Mapping):
            return None
        info = raw.get("message_info")
        user_info = info.get("user_info") if isinstance(info, Mapping) else None
        extra = info.get("additional_config") if isinstance(info, Mapping) else None
        sender_id = str(user_info.get("user_id") or "").strip() if isinstance(user_info, Mapping) else ""
        self_id = str(extra.get("self_id") or "").strip() if isinstance(extra, Mapping) else ""
        if not self_id:
            self_id = str(await self.ctx.config.get("bot.qq_account", "") or "").strip()
        real_seq = str(extra.get("napcat_group_real_seq") or "").strip() if isinstance(extra, Mapping) else ""
        at_targets, quoted_id = extract_at_and_reply(raw)
        quoted_sender_id, quoted_is_self = await self._resolve_quoted_sender(session_id, quoted_id, self_id)
        accounts = set(self.config.routing.account_ids)
        is_bot_sender = bool(sender_id and sender_id in accounts and sender_id != self_id)
        addressed_other_bot = (
            not is_bot_sender
            and bool(at_targets)
            and any(target in accounts and target != self_id for target in at_targets)
            and self_id not in at_targets
            and "all" not in at_targets
        )
        meta = GroupMessageMeta(
            session_id=session_id,
            group_id=group_id,
            message_id=message_id,
            real_seq=real_seq,
            sender_id=sender_id,
            at_targets=at_targets,
            quoted_id=quoted_id,
            quoted_sender_id=quoted_sender_id,
            quoted_is_self=quoted_is_self,
            addressed_other_bot=addressed_other_bot,
            bot_chatter_blocked=False,
            received_at=time.time(),
        )
        self._chat_guard.remember_meta(meta)
        return meta

    @staticmethod
    def _prepare_database(database: Path) -> None:
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database, timeout=2.0)) as conn, conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(
                """
                create table if not exists group_command_claims (
                    source text not null,
                    group_id text not null,
                    message_id text not null,
                    account_id text not null,
                    primary key (source, group_id, message_id)
                ) without rowid
                """
            )
            GroupChatCoordinator.prepare_tables(conn)

    @staticmethod
    def _claim(database: Path, source: str, group_id: str, message_id: str, account_id: str) -> bool:
        with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=0.25)) as conn, conn:
            result = conn.execute(
                """
                insert into group_command_claims (source, group_id, message_id, account_id)
                values (?, ?, ?, ?)
                on conflict (source, group_id, message_id) do nothing
                """,
                (source, group_id, message_id, account_id),
            )
            return result.rowcount == 1


def create_plugin() -> QQBotCommandRouterPlugin:
    return QQBotCommandRouterPlugin()
