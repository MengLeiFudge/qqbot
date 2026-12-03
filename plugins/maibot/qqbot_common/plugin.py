from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, ClassVar, cast

import asyncio
import sqlite3
import time

from maibot_sdk import API, CONFIG_RELOAD_SCOPE_SELF, ON_BOT_CONFIG_RELOAD, Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

from .chat_guard import (
    GroupChatCoordinator,
    GroupMessageMeta,
    extract_at_and_reply,
    has_reply_tool_call,
    parse_reply_tool_target,
)
from .coordination import CoordinationStore
from .message_facts import leading_mention_targets, message_user_names


class PluginSection(PluginConfigBase):
    """公共插件基础配置。"""

    __ui_label__ = "插件"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="是否启用 QQBot 迁移公共能力")
    config_version: str = Field(default="0.1.2", description="配置版本")


class StorageSection(PluginConfigBase):
    """迁移期共享存储配置。"""

    __ui_label__ = "存储"
    __ui_order__ = 1

    legacy_runtime_root: str = Field(
        default="",
        description="业务数据根；留空时使用当前 MaiBot 插件数据目录",
    )
    coordination_db_name: str = Field(
        default="maibot_coordination.sqlite3",
        description="MaiBot 多实例仲裁数据库文件名",
    )


class RoutingSection(PluginConfigBase):
    """多机器人命令仲裁与群固定指令认领配置。"""

    __ui_label__ = "路由"
    __ui_order__ = 2

    bot_account_ids: list[str] = Field(default_factory=list, description="参与命令仲裁的机器人 QQ 列表")
    database_path: str = Field(default="", description="所有参与账号共用的本机 SQLite 文件绝对路径")
    claim_ttl_seconds: int = Field(default=12, ge=2, le=120, description="命令唯一执行声明有效期")
    claim_bucket_seconds: int = Field(default=4, ge=1, le=30, description="无统一消息 ID 时的时间桶长度")


class ChatGuardSection(PluginConfigBase):
    """群聊防乱插话与多机防撞配置。"""

    __ui_label__ = "群聊守卫"
    __ui_order__ = 3

    enabled: bool = Field(default=True, description="启用群聊防乱插话、防互回与多机防撞仲裁")
    ambient_cooldown_seconds: float = Field(default=18.0, ge=0.0, le=600.0, description="同群任一机器人回复后其他自由插话的冷却秒数")
    self_followup_cooldown_seconds: float = Field(default=25.0, ge=0.0, le=600.0, description="本机群聊回复后无新直接呼叫时的连环插话冷却秒数")
    bot_chatter_cooldown_seconds: float = Field(default=600.0, ge=0.0, le=3600.0, description="同群姐妹机器人之间明确艾特互动的共享冷却秒数")
    direct_followup_window_seconds: float = Field(default=30.0, ge=0.0, le=300.0, description="同一群友刚直接呼叫本机后的连续补充宽限秒数")
    intimate_group_ids: list[str] = Field(default_factory=list, description="专属小窝群号列表，使用宽松冷却")
    intimate_ambient_cooldown_seconds: float = Field(default=3.0, ge=0.0, le=600.0)
    intimate_self_followup_cooldown_seconds: float = Field(default=8.0, ge=0.0, le=600.0)
    intimate_bot_chatter_cooldown_seconds: float = Field(default=45.0, ge=0.0, le=3600.0)

    def cooldowns_for(self, group_id: str) -> tuple[float, float, float]:
        """依次返回群内插话、本机连发、姐妹互动冷却秒数。"""
        if group_id in self.intimate_group_ids:
            return (self.intimate_ambient_cooldown_seconds, self.intimate_self_followup_cooldown_seconds,
                    self.intimate_bot_chatter_cooldown_seconds)
        return self.ambient_cooldown_seconds, self.self_followup_cooldown_seconds, self.bot_chatter_cooldown_seconds


class CommonConfig(PluginConfigBase):
    """公共插件完整配置。"""

    plugin: PluginSection = Field(default_factory=PluginSection)
    storage: StorageSection = Field(default_factory=StorageSection)
    routing: RoutingSection = Field(default_factory=RoutingSection)
    chat_guard: ChatGuardSection = Field(default_factory=ChatGuardSection)


class QQBotCommonPlugin(MaiBotPlugin):
    """为拆分后的 QQBot 功能插件提供跨实例公共能力与群聊协调。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = CommonConfig
    config_reload_subscriptions: ClassVar[Iterable[str]] = (ON_BOT_CONFIG_RELOAD,)
    _database: Path | None = None

    def __init__(self) -> None:
        super().__init__()
        self._chat_guard = GroupChatCoordinator()
        self._self_id = ""

    @property
    def _settings(self) -> CommonConfig:
        return cast(CommonConfig, self.config)

    async def on_load(self) -> None:
        """初始化协调数据库、群固定指令认领库与群聊守卫状态。"""

        self._database = None
        self._chat_guard.clear()
        if not self._settings.plugin.enabled:
            return
        await self._reload_self_id()
        self._store()
        self.ctx.logger.info("QQBot 迁移公共能力已加载，数据根=%s", self._runtime_root())
        try:
            database = await self._prepare_group_database()
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.ctx.logger.error("群固定指令认领库未就绪: error_type=%s", type(exc).__name__)
            return
        self._database = database
        if database is None:
            self.ctx.logger.info("未配置 routing.database_path，跳过群固定指令认领与群聊协调")
            return
        self.ctx.logger.info(
            "QQBot 固定指令认领与群聊协调已就绪，参与账号数=%s，数据库=%s，群聊守卫=%s",
            len(set(self._settings.routing.bot_account_ids)),
            database,
            self._settings.chat_guard.enabled,
        )

    async def on_unload(self) -> None:
        """释放认领库路径并清空群聊守卫状态。"""

        self._database = None
        self._chat_guard.clear()

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        """插件自身配置热更新后重建认领库与群聊守卫状态。"""

        del config_data
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            self.ctx.logger.info("QQBot 迁移公共配置已更新: %s", version)
            await self.on_load()
        elif scope == ON_BOT_CONFIG_RELOAD:
            await self._reload_self_id()

    async def _reload_self_id(self) -> None:
        """加载时读取本机 QQ，消息 Hook 优先使用消息提供的协议身份。"""
        try:
            async with asyncio.timeout(2):
                value = await self.ctx.config.get("bot.qq_account", "")
            self._self_id = str(value or "").strip()
        except Exception as exc:
            self._self_id = ""
            self.ctx.logger.warning("读取本机 QQ 失败: error_type=%s", type(exc).__name__)

    @API("qqbot.route.claim", description="为固定命令选择唯一 MaiBot 执行实例", version="1", public=True)
    async def claim_command(
        self,
        feature: str,
        text: str,
        user_id: str,
        group_id: str,
        self_id: str,
        timestamp: float = 0.0,
        at_target_ids: list[str] | None = None,
    ) -> dict[str, object]:
        """返回当前 self_id 是否拥有这次命令执行权。"""

        if not self._settings.plugin.enabled:
            return {"claimed": False, "owner_self_id": ""}
        claimed = self._store().claim_command(
            feature=feature,
            text=text,
            user_id=user_id,
            group_id=group_id,
            self_id=self_id,
            timestamp=timestamp,
            at_target_ids=at_target_ids or [],
            bot_account_ids=self._settings.routing.bot_account_ids,
            ttl_seconds=self._settings.routing.claim_ttl_seconds,
            bucket_seconds=self._settings.routing.claim_bucket_seconds,
        )
        return {"claimed": claimed, "owner_self_id": self_id if claimed else ""}

    @API("qqbot.identity.display_name", description="解析群维度用户显示名", version="1", public=True)
    async def resolve_display_name(self, group_id: str, user_id: str) -> dict[str, str]:
        """返回当前群优先的群名片或 QQ 昵称。"""

        return {"display_name": self._store().resolve_display_name(group_id.strip(), user_id.strip())}

    @API("qqbot.storage.runtime_root", description="返回迁移期 QQBot 业务数据根", version="1", public=True)
    async def runtime_root(self) -> dict[str, str]:
        """向依赖插件公开当前业务数据根。"""

        return {"path": str(self._runtime_root())}

    @HookHandler(
        "chat.command.before_execute",
        name="qqbot_bot_command_sender_gate",
        description="阻止已配置机器人账号触发固定命令",
        mode=HookMode.BLOCKING,
        order=HookOrder.EARLY,
        timeout_ms=1500,
        error_policy=ErrorPolicy.ABORT,
    )
    async def block_bot_command_sender(
        self,
        message: object = None,
        **kwargs: Any,
    ) -> dict[str, str]:
        """放行姐妹机器人聊天消息进入上下文，但阻止其触发固定命令。"""

        del kwargs
        if not self._settings.plugin.enabled:
            return {"action": "continue"}
        if should_block_configured_bot_sender(message, self._settings.routing.bot_account_ids):
            return {"action": "abort"}
        return {"action": "continue"}

    @HookHandler(
        "chat.receive.after_process",
        name="qqbot_group_name_cache",
        description="缓存群消息中的群名片和 QQ 昵称",
        mode=HookMode.OBSERVE,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def cache_group_name(
        self,
        message: object = None,
        **kwargs: Any,
    ) -> None:
        """异步更新共享群昵称缓存，不干预消息链。"""

        del kwargs
        if not self._settings.plugin.enabled:
            return None
        group_id, user_id = _message_scope(message)
        if not group_id or not user_id:
            return None
        nickname, cardname = message_user_names(message)
        self._store().remember_name(
            group_id=group_id,
            user_id=user_id,
            nickname=nickname,
            cardname=cardname,
            updated_at=0.0,
        )
        return None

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
        **kwargs: Any,
    ) -> dict[str, str]:
        """按群消息真实序号在多个账号之间独占认领群固定指令。"""

        del kwargs
        allowed = {"action": "continue"}
        blocked = {"action": "abort"}
        database = self._database
        if (
            not self._settings.plugin.enabled
            or not self._settings.routing.database_path.strip()
            or not plugin_id.startswith("mlj.qqbot-")
            or message.get("platform") != "qq"
        ):
            return allowed
        info = message.get("message_info")
        if not isinstance(info, Mapping):
            return allowed
        group = info.get("group_info")
        if not isinstance(group, Mapping):
            return allowed
        group_id = str(group.get("group_id") or "")
        if not group_id:
            return allowed
        extra = info.get("additional_config")
        account_id = str(extra.get("self_id") or "") if isinstance(extra, Mapping) else ""
        accounts = set(self._settings.routing.bot_account_ids)
        if account_id not in accounts or database is None or not isinstance(extra, Mapping):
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
        timeout_ms=3000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def observe_group_message(
        self,
        message: object = None,
        **kwargs: Any,
    ) -> dict[str, object]:
        """记录群消息的 @ 与引用对象，并在不该触发本机时清理错位触发标记。"""

        if not self._settings.plugin.enabled or not self._settings.chat_guard.enabled or not isinstance(message, Mapping):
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
            self_id = self._self_id
        real_seq = str(extra.get("napcat_group_real_seq") or "").strip() if isinstance(extra, Mapping) else ""
        accounts = set(self._settings.routing.bot_account_ids)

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
                    _, _, bot_chatter_cooldown = self._settings.chat_guard.cooldowns_for(group_id)
                    try:
                        allowed_chatter = await asyncio.to_thread(
                            self._chat_guard.can_bot_chatter,
                            database,
                            group_id,
                            bot_chatter_cooldown,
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

        wake_intimate_group = (
            not clear_trigger
            and not is_bot_sender
            and not addressed_other_bot
            and bool(sender_id)
            and group_id in self._settings.chat_guard.intimate_group_ids
        )
        if wake_intimate_group:
            self._chat_guard.record_direct_call(session_id, sender_id, now)
            if not message.get("is_at") or not message.get("is_mentioned"):
                updated_message = dict(message)
                updated_message["is_at"] = True
                updated_message["is_mentioned"] = True
                return {
                    "action": "continue",
                    "modified_kwargs": {**kwargs, "message": updated_message},
                }
            return {"action": "continue"}

        if not clear_trigger:
            return {"action": "continue"}

        updated_message = dict(message)
        updated_message["is_at"] = False
        updated_message["is_mentioned"] = False
        if isinstance(extra, Mapping) and (extra.get("at_bot") or extra.get("is_mentioned")):
            updated_extra = dict(extra)
            updated_extra["at_bot"] = False
            updated_extra["is_mentioned"] = False
            updated_info = dict(info) if isinstance(info, Mapping) else {}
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
        **kwargs: Any,
    ) -> dict[str, object]:
        """在 Planner 输出回复前校验对话对象，空输出与无回复工具时直接放行。"""

        if (
            not self._settings.plugin.enabled
            or not self._settings.chat_guard.enabled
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

        self_id = self._self_id
        accounts = set(self._settings.routing.bot_account_ids)
        database = self._database
        if not self_id or self_id not in accounts or database is None:
            return {"action": "continue"}

        now = time.time()
        guard_cfg = self._settings.chat_guard
        ambient_cooldown, self_followup_cooldown, bot_chatter_cooldown = guard_cfg.cooldowns_for(group_id)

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
                    bot_chatter_cooldown,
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
        if self._chat_guard.should_block_self_followup(session_id, now, self_followup_cooldown):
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
                ambient_cooldown_seconds=ambient_cooldown,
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
        **kwargs: Any,
    ) -> None:
        """记录本机群消息，并刷新群聊活动时间供其他实例防撞。"""

        del kwargs
        if not sent or not self._settings.plugin.enabled or not isinstance(message, Mapping):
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
        self_id = self._self_id
        if database is not None and self_id and group_id:
            try:
                await asyncio.to_thread(self._chat_guard.touch_group_activity, database, group_id, self_id, now)
            except sqlite3.Error:
                pass
        return None

    def _drop_reply(self, kwargs: Mapping[str, object], session_id: str, reason: str) -> dict[str, object]:
        """清空本轮 Planner 回复输出并保留其余 Hook 参数。"""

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
            self_id = self._self_id
        real_seq = str(extra.get("napcat_group_real_seq") or "").strip() if isinstance(extra, Mapping) else ""
        at_targets, quoted_id = extract_at_and_reply(raw)
        quoted_sender_id, quoted_is_self = await self._resolve_quoted_sender(session_id, quoted_id, self_id)
        accounts = set(self._settings.routing.bot_account_ids)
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

    def _runtime_root(self) -> Path:
        root = self._settings.storage.legacy_runtime_root.strip()
        return Path(root).expanduser().resolve() if root else self.ctx.paths.data_dir.resolve()

    def _store(self) -> CoordinationStore:
        db_name = Path(self._settings.storage.coordination_db_name).name
        if not db_name:
            raise ValueError("coordination_db_name 不能为空")
        return CoordinationStore(self._runtime_root() / db_name)

    async def _prepare_group_database(self) -> Path | None:
        """按需准备群固定指令认领与群聊守卫共用库，未配置时关闭相关能力。"""

        raw_path = self._settings.routing.database_path.strip()
        if not raw_path:
            return None
        accounts = self._settings.routing.bot_account_ids
        if not accounts or not all(qq.isascii() and qq.isdecimal() for qq in accounts):
            raise ValueError("routing.bot_account_ids 必须包含参与认领的 QQ 号")
        database = Path(raw_path).expanduser()
        if not database.is_absolute():
            raise ValueError("routing.database_path 必须是本机数据库文件的绝对路径")
        await asyncio.to_thread(self._prepare_database, database)
        return database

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


def should_block_configured_bot_sender(message: object, bot_account_ids: list[str]) -> bool:
    """普通机器人消息需要中止，结构化协议事件留给对应业务 Hook。"""

    if isinstance(message, dict) and bool(message.get("is_notify")):
        return False
    return is_configured_bot_sender(message, bot_account_ids)


def is_configured_bot_sender(message: object, bot_account_ids: list[str]) -> bool:
    """判断消息发送者是否属于当前配置的机器人账号集合。"""

    _, user_id = _message_scope(message)
    bot_ids = {str(item).strip() for item in bot_account_ids if str(item).strip()}
    return bool(user_id) and user_id in bot_ids


def _message_scope(message: object) -> tuple[str, str]:
    if not isinstance(message, dict):
        return "", ""
    message_info = message.get("message_info")
    if not isinstance(message_info, dict):
        return "", ""
    group_info = message_info.get("group_info")
    user_info = message_info.get("user_info")
    group_id = str(group_info.get("group_id") or "").strip() if isinstance(group_info, dict) else ""
    user_id = str(user_info.get("user_id") or "").strip() if isinstance(user_info, dict) else ""
    return group_id, user_id


def create_plugin() -> QQBotCommonPlugin:
    """创建 QQBot 公共能力插件实例。"""

    return QQBotCommonPlugin()
