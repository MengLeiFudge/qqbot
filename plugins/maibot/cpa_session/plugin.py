"""将真实聊天会话标识交给 CPA，生成仍使用 MaiBot 现有 Responses 客户端。"""

from collections import OrderedDict
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import quote
from uuid import uuid4

import asyncio
import os
import sqlite3
import time

from maibot_sdk import API, Field, HookHandler, LLMProvider, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder

from src.config.model_configs import APIProvider
from src.llm_models.model_client.base_client import ResponseRequest
from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient
from src.llm_models.payload_content.context_item import ContextItem, ContextItemBuilder, ReasoningItem, RoleType
from src.llm_models.payload_content.context_snapshot import (
    deserialize_context_items_snapshot,
    serialize_context_item_snapshot,
    serialize_context_items_snapshot,
)
from src.llm_models.request_snapshot import (
    deserialize_model_info_snapshot,
    deserialize_response_format_snapshot,
    deserialize_tool_options_snapshot,
)

from .history_window import HistoryWindows, compact_tail, order_request
from .interruption import ReplyInterruption, ReplyTurn
from .planner_history import HISTORICAL_TOOL_NOTE, PlannerHistory
from .prefix_trace import PrefixTrace
from .route_key import daily_cache_key
from .time_context import place_source_times
from .vision_cache import VisionCache, vision_cache_key


_LOOPBACK_NO_PROXY = ("127.0.0.1", "localhost", "::1")


def _ensure_loopback_no_proxy() -> None:
    """避免 Windows 系统代理劫持发往本机 CPA (127.0.0.1) 的 httpx 请求。"""
    existing = []
    for key in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(key, "")
        for entry in raw.split(","):
            item = entry.strip()
            if item and item not in existing:
                existing.append(item)
    merged = ",".join(dict.fromkeys((*_LOOPBACK_NO_PROXY, *existing)))
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged

FOLLOWUP_WINDOW_SECONDS = 0.4
STATIC_RULE_ORDER = (
    "qqbot_identity:static",
    "qqbot_identity:relation",
    "qqbot_proactive:static",
    "qqbot_visual:static",
    "qqbot_web_search:static",
    "qqbot_workspace:static",
)


def _static_rules_first(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将各插件标记的静态项按固定顺序放在主系统提示词之后。"""
    if not items or items[0].get("item_type") != "SystemMessageItem":
        return items
    static_rules = {}
    remaining = []
    for item in items[1:]:
        item_id = item["meta"]["item_id"]
        if item.get("item_type") == "SystemMessageItem" and item_id in STATIC_RULE_ORDER:
            static_rules[item_id] = item
        else:
            remaining.append(item)
    if not static_rules:
        return items
    return [items[0], *(static_rules[key] for key in STATIC_RULE_ORDER if key in static_rules), *remaining]


class PluginSection(PluginConfigBase):
    """CPA 会话透传插件的启用配置。"""

    enabled: bool = Field(default=True, description="启用 CPA 会话透传")
    config_version: str = Field(default="0.1.0", description="配置版本")


class SessionConfig(PluginConfigBase):
    """只声明插件自身配置，地址、密钥和生成参数沿用模型配置。"""

    plugin: PluginSection = Field(default_factory=PluginSection)


class CPASessionPlugin(MaiBotPlugin):
    """通过请求 Hook 关联会话，复用原生客户端完成模型调用。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = SessionConfig
    CACHE_LIMIT = 4096

    def __init__(self) -> None:
        """仅保存有界的请求关联与原生回放项，不保存聊天或凭据文件。"""
        super().__init__()
        self._sessions: OrderedDict[str, tuple[str, bool]] = OrderedDict()
        self._replay: OrderedDict[str, ContextItem] = OrderedDict()
        self._history_windows = HistoryWindows()
        self._planner_history = PlannerHistory()
        self._prefix_trace = PrefixTrace(limit=24)
        self._instance_name = Path(__file__).resolve().parents[2].name
        self._interruption = ReplyInterruption()
        self._vision_cache: VisionCache | None = None
        self._ext_heartbeat_task: asyncio.Task[None] | None = None

    async def _ext_heartbeat_loop(self, heartbeat_path: Path) -> None:
        """定期刷新扩展插件组存活时间戳，供核心组看门狗检测 Runner 失联。"""
        while True:
            try:
                heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
                heartbeat_path.write_text(f"{time.time():.3f}\n", encoding="utf-8")
            except OSError:
                pass
            await asyncio.sleep(15)

    async def on_load(self) -> None:
        """报告本地 Provider 已就绪，不在加载时调用模型。"""
        instance_root = Path(__file__).resolve().parents[2]
        heartbeat_path = instance_root / ".runtime" / "ext_runner.heartbeat"
        if self._ext_heartbeat_task is None or self._ext_heartbeat_task.done():
            self._ext_heartbeat_task = asyncio.create_task(
                self._ext_heartbeat_loop(heartbeat_path), name="cpa_session.ext_heartbeat",
            )
        cache = VisionCache(Path(__file__).resolve().parents[3] / "data/shared/vlm_cache.sqlite3", self.ctx.logger)
        try:
            await asyncio.to_thread(cache.initialize)
        except (OSError, sqlite3.Error) as exc:
            self.ctx.logger.warning("共享识图缓存初始化失败: error_type=%s", type(exc).__name__)
        else:
            self._vision_cache = cache
            self.ctx.logger.info("四实例共享识图缓存已就绪")
        self.ctx.logger.info("CPA 会话透传已加载：client_type=cpa_responses")

    async def on_unload(self) -> None:
        """卸载时停止扩展组心跳任务。"""
        task = self._ext_heartbeat_task
        self._ext_heartbeat_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        """SDK 更新插件配置后报告版本，不维护额外配置副本。"""
        del scope, config_data
        self.ctx.logger.info("CPA 会话透传配置已更新：version=%s", version)

    @HookHandler("chat.receive.after_process", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def receive(self, message: Any = None, **_kwargs: Any) -> dict:
        """新消息只更新本地轮次并取消过期请求，不向框架重复投递消息。"""
        if isinstance(message, dict):
            self._interruption.observe(message)
        return {"action": "continue"}

    @HookHandler("maisaka.planner.after_response", mode=HookMode.BLOCKING, order=HookOrder.EARLY)
    async def discard_old_plan(self, session_id: str = "", **kwargs: Any) -> dict:
        """模型返回与新消息交错时，不执行旧快照产生的工具调用。"""
        turn = self._interruption.turns.get(session_id)
        if turn is not None and turn.stale:
            await self._resume_cancelled(session_id, turn)
            self.ctx.logger.info("新补充已取代旧规划，已请求原生循环重新处理")
            return {"action": "continue", "modified_kwargs": {**kwargs, "session_id": session_id, "output_items": []}}
        return {"action": "continue"}

    @HookHandler("maisaka.reply.before_post_process", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def discard_old_reply(self, session_id: str = "", **kwargs: Any) -> dict:
        """尚未发出首条时，过期正文不进入分段和发送。"""
        turn = self._interruption.reply_turns.get(session_id)
        if turn is not None and turn.stale:
            await self._resume_cancelled(session_id, turn)
            self.ctx.logger.info("新补充已取代旧正文，已请求原生回复器重写")
            return {"action": "continue", "modified_kwargs": {**kwargs, "session_id": session_id, "response": ""}}
        return {"action": "continue"}

    @HookHandler("send_service.before_send", mode=HookMode.BLOCKING, order=HookOrder.EARLY, error_policy=ErrorPolicy.ABORT)
    async def check_before_send(self, message: Any = None, reply_message_id: str = "", **_kwargs: Any) -> dict:
        """只拦截带实际回复锚点的过期首段。"""
        session_id = message.get("session_id") if isinstance(message, dict) else None
        turn = self._interruption.reply_turns.get(session_id)
        if turn is not None and reply_message_id == turn.target_id and turn.stale:
            await self._resume_cancelled(session_id, turn)
            return {"action": "abort"}
        return {"action": "continue"}

    @HookHandler("send_service.after_send", mode=HookMode.BLOCKING, order=HookOrder.EARLY)
    async def mark_first_sent(
        self, message: Any = None, sent: bool = False, reply_message_id: str = "", **_kwargs: Any,
    ) -> dict:
        """记录成功发送的正文回执，并关闭对应回复轮次的取消资格。"""
        session_id = message.get("session_id") if isinstance(message, dict) else None
        turn = self._interruption.reply_turns.get(session_id)
        if sent and turn is not None and reply_message_id == turn.target_id:
            turn.first_sent = True
            planner = self._interruption.turns.get(session_id)
            if planner is not None:
                planner.first_sent = True
        if sent is True and isinstance(message, dict):
            self._planner_history.record_sent(message)
        return {"action": "continue"}

    @API("resume_cancelled_reply", description="重新排队被同发送者补充取消的待发送回复", version="1", public=True)
    async def resume_cancelled_reply(self, session_id: str, reply_message_id: str, **_kwargs: Any) -> dict:
        """首条发送前核对真实回复目标，复用同一个轮次的排队资格。"""
        turn = self._interruption.reply_turns.get(session_id)
        if turn is None or turn.target_id != reply_message_id or not turn.stale:
            return {"stale": False, "queued": False}
        await self._resume_cancelled(session_id, turn)
        return {"stale": True, "queued": turn.resume_queued}

    async def _resume_cancelled(self, session_id: str | None, turn: ReplyTurn) -> None:
        """每个被补充取代的轮次只排队一次，绕过空响应引起的空闲等待。"""
        if not isinstance(session_id, str) or not session_id or turn.resume_queued or self._interruption.closing:
            return
        turn.resume_queued = True
        try:
            await asyncio.sleep(FOLLOWUP_WINDOW_SECONDS)
            if self._interruption.closing or not turn.stale:
                turn.resume_queued = False
                return
            prompt_text = (
                "上一轮规划或草稿因同一发言者补充了新消息而取消。请结合群聊完整上下文重新判断是否真的在和你说话、是否需要回复；如果只是群友之间的对话，直接结束本轮保持旁观。"
                if turn.is_group
                else "上一轮答复因对方补充了新消息而取消，请结合私聊完整上下文重新处理。"
            )
            async with asyncio.timeout(5):
                result = await self.ctx.maisaka.trigger_proactive(
                    session_id,
                    prompt_text,
                    reason="新补充取代尚未发送的回复",
                    metadata={"source_message_id": turn.target_id or turn.source_id, "latest_message_id": turn.latest_source_id},
                )
            if not isinstance(result, dict) or result.get("queued") is not True:
                raise RuntimeError("框架未确认重新排队")
        except Exception as exc:
            turn.resume_queued = False
            self.ctx.logger.error("取消后重新排队失败: session_id=%s error=%s", session_id, exc)

    @HookHandler("maisaka.planner.before_request", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def planner_session(
        self, session_id: str = "", items: Any = None, tool_definitions: Any = None, **kwargs: Any,
    ) -> dict:
        """组织静态规则前缀并登记会话；仅带回复工具的规划建立回复轮次。"""
        self._remember_session(session_id, items, False)
        if isinstance(tool_definitions, list) and any(
            isinstance(tool, dict) and isinstance(tool.get("function"), dict)
            and tool["function"].get("name") == "reply" for tool in tool_definitions
        ):
            self._interruption.bind(session_id, items)
        ordered_items = _static_rules_first(items)
        if ordered_items is not items:
            return {"action": "continue", "modified_kwargs": {
                **kwargs, "session_id": session_id, "items": ordered_items, "tool_definitions": tool_definitions,
            }}
        return {"action": "continue"}

    @HookHandler("maisaka.replyer.before_model_request", mode=HookMode.BLOCKING, order=HookOrder.LATE)
    async def replyer_session(
        self, session_id: str = "", items: Any = None, reply_message_id: str = "", **_kwargs: Any,
    ) -> dict:
        """把回复器请求绑定到 Planner 实际选中的消息。"""
        self._remember_session(session_id, items, True)
        if reply_message_id:
            self._interruption.bind(session_id, items, reply_message_id)
        return {"action": "continue"}

    def _remember_session(self, session_id: str, items: Any, replyer: bool) -> None:
        """按框架分配的 Item ID 关联会话；不从正文或昵称推断身份。"""
        if not session_id or not isinstance(items, list):
            raise ValueError("CPA 会话透传需要 Hook 提供 session_id 和 items")
        for item in items:
            item_id = item["meta"]["item_id"]
            if item_id in STATIC_RULE_ORDER:
                continue
            self._sessions[item_id] = (session_id, replyer)
            self._sessions.move_to_end(item_id)
        while len(self._sessions) > self.CACHE_LIMIT:
            self._sessions.popitem(last=False)

    @LLMProvider("cpa_responses", name="CPA 会话透传", version="0.1.1")
    async def generate(self, operation: str, request: dict[str, Any]) -> dict[str, Any]:
        """还原公开请求类型，加会话头后直接交给原生 Responses 客户端。"""
        if operation != "response" or request["item_schema_version"] != 1:
            raise ValueError("CPA 会话 Provider 只接收 Context Item schema 1 的生成请求")
        snapshot = request["context_items"]
        # 主提示词的 Item ID 由本轮独立生成。共享的历史消息 ID 仅作兜底。
        session = self._sessions.get(snapshot[0]["meta"]["item_id"]) if snapshot else None
        if session is None:
            session = next(
                (self._sessions[item_id] for item in reversed(snapshot)
                 if (item_id := item["meta"]["item_id"]) in self._sessions),
                None,
            )
        session_id, replyer = session if session is not None else (request.get("logical_turn_id") or uuid4().hex, False)
        transition = ""
        restored_tools = False
        if session is not None:
            snapshot = _static_rules_first(snapshot)
            if not replyer:
                snapshot = place_source_times(snapshot)
            snapshot = self._history_windows.retain(session, snapshot, static_rules=STATIC_RULE_ORDER)
            transition = self._history_windows.transition(session)
            if not replyer:
                snapshot, restored_tools = self._planner_history.prepare(
                    session_id, snapshot, request["tool_options"], contiguous=transition in {"append", "batch"},
                )
            snapshot = compact_tail(order_request(snapshot, replyer=replyer, static_rules=STATIC_RULE_ORDER))
        items = deserialize_context_items_snapshot(snapshot)
        if restored_tools:
            items.append(
                ContextItemBuilder().set_role(RoleType.System).add_text_content(HISTORICAL_TOOL_NOTE).build()
            )

        cache = self._vision_cache
        if cache is not None and session is None and not request["tool_options"]:
            key = await asyncio.to_thread(vision_cache_key, request, items)
            if key is not None:
                return await cache.generate(key, session_id, lambda: self._generate_native(request, items, session_id, replyer))
        return await self._generate_native(request, items, session_id, replyer, history_transition=transition)

    async def _generate_native(
        self, request: dict[str, Any], items: list[ContextItem], session_id: str, replyer: bool,
        *, history_transition: str = "",
    ) -> dict[str, Any]:
        # RPC 快照不携带 replay。相同 Item 未经 Hook 改写时复用本插件的原生回放项。
        for index, item in enumerate(items):
            cached = self._replay.get(item.meta.item_id)
            if cached is not None:
                before = serialize_context_item_snapshot(cached)
                current = serialize_context_item_snapshot(item)
                before.pop("meta")
                current.pop("meta")
                if before == current:
                    items[index] = replace(cached, meta=item.meta)
                    self._replay.move_to_end(item.meta.item_id)

        extra = dict(request["extra_params"])
        headers = {
            key: value for key, value in (extra.get("headers") or {}).items()
            if key.lower() not in {"x-client-request-id", "x-opencode-session", "x-session-id", "user-agent"}
        }
        stage = "replyer" if replyer else "planner"
        cache_key = daily_cache_key(self._instance_name, stage, session_id)
        headers.update({
            "x-opencode-session": quote(session_id, safe=":"),
            "X-Session-ID": cache_key,
            "User-Agent": "QQBot/MaiBot-cpa-session/0.1.1",
        })
        extra["headers"] = headers
        if request["model_info"]["model_identifier"] == "qqbot-deepseek-flash":
            body = dict(extra.get("body") or {})
            body["prompt_cache_key"] = cache_key
            extra["body"] = body
        tools = deserialize_tool_options_snapshot(request["tool_options"])
        native_request = ResponseRequest(
            model_info=deserialize_model_info_snapshot(request["model_info"]),
            context_items=items,
            tool_options=sorted(tools, key=lambda option: option.name) if tools else tools,
            max_tokens=request["max_tokens"],
            temperature=request["temperature"],
            response_format=deserialize_response_format_snapshot(request["response_format"]),
            extra_params=extra,
            logical_turn_id=request.get("logical_turn_id") or uuid4().hex,
        )
        _ensure_loopback_no_proxy()
        client = OpenAIResponsesClient(APIProvider.model_validate(request["api_provider"]))
        turn = (self._interruption.reply_turns if replyer else self._interruption.turns).get(session_id)
        try:
            usages = []
            # 保留原生 Replyer 仅有推理时续写一次的行为，两次请求均可被新消息取代。
            for attempt in range(2):
                response = await self._interruption.request(client, native_request, turn)
                if response is None:
                    await self._resume_cancelled(session_id, cast(ReplyTurn, turn))
                    self.ctx.logger.info("同发送者的新补充已取消旧模型请求，已请求重新处理")
                    return {"item_schema_version": 1, "output_items": [], "status": "cancelled",
                            "usage": None, "raw_data": {"cancelled_by_new_message": True}}
                if response.usage is not None:
                    usages.append(asdict(response.usage))
                if (attempt or not replyer or not any(isinstance(item, ReasoningItem) for item in response.output_items)
                        or (response.content or "").strip()):
                    break
                native_request.context_items.extend(response.output_items)
            for item in response.output_items:
                self._replay[item.meta.item_id] = item
            while len(self._replay) > self.CACHE_LIMIT:
                self._replay.popitem(last=False)
            raw_data = response.provider_response
            if history_transition and isinstance(raw_data, dict):
                prefix = self._prefix_trace.compare(cache_key, response.request_wire_payload)
                if prefix is not None:
                    prefix["history_transition"] = history_transition
                    raw_data = {**raw_data, "qqbot_prefix_diagnostic": prefix}
            return {
                "item_schema_version": 1,
                "output_items": serialize_context_items_snapshot(response.output_items),
                "response_id": response.generation_trace.response_id if response.generation_trace else None,
                "status": response.generation_trace.status if response.generation_trace else "completed",
                "usage": {
                    key: sum(usage[key] for usage in usages)
                    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
                } if usages else None,
                "raw_data": raw_data,
            }
        finally:
            await cast(Any, client).client.close()

    async def on_unload(self) -> None:
        """释放本插件的会话关联及原生回放项。"""
        await self._interruption.close()
        self._sessions.clear()
        self._replay.clear()
        self._history_windows.clear()
        self._planner_history.clear()
        self._prefix_trace.clear()


def create_plugin() -> MaiBotPlugin:
    """由 Runner 通过公开 SDK 加载本地 Provider 插件。"""
    return CPASessionPlugin()
