from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar, cast
from uuid import uuid4

import asyncio
import json
import math
import time

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import HookMode

from .bridge import probe_game, validate_bridge_url
from .state import AutoplayState, MAX_CYCLES, MAX_GOAL_LENGTH, MAX_INTERVAL, MAX_REASON_LENGTH, MIN_INTERVAL, resting_until, timestamp


PLUGIN_ID = "mlj.qqbot-shapez-autoplay"
IDENTITY_ID = "mlj.qqbot-identity"
POLL_SECONDS = 12
PROBE_NOTICE_ATTEMPT = 4
PLANNER_TIMEOUT_SECONDS = 180
DEFAULT_GOAL = "继续当前存档的主线里程碑，按交付验算逐步推进。"
DENIED = "Shapez 挂机工具只在已核验的主人 QQ 私聊中使用。"
LIMIT_REASON = "已达到挂机周期上限。"


class PluginSection(PluginConfigBase):
    enabled: bool = Field(default=False, description="是否在本实例启用 Shapez 挂机插件")
    config_version: str = Field(default="0.1.0", description="配置版本")


class QuietHours(PluginConfigBase):
    start_hour: int = Field(default=0, ge=0, le=23, description="静默开始小时，按本机时间")
    end_hour: int = Field(default=0, ge=0, le=23, description="恢复小时，与开始相同表示关闭")

    def contains(self, hour: int) -> bool:
        start, end = self.start_hour, self.end_hour
        return start <= hour < end if start <= end else hour >= start or hour < end


class AutoplaySection(PluginConfigBase):
    bot_qq: str = Field(default="", description="允许执行挂机的本机机器人 QQ")
    bridge_url: str = Field(default="ws://127.0.0.1:8765", description="Shapez 本机守护桥地址，留空关闭探测")
    bridge_token: str = Field(default="", description="本机桥令牌，桥未启用令牌时留空")
    default_interval_seconds: int = Field(default=45, ge=MIN_INTERVAL, le=MAX_INTERVAL)
    default_max_cycles: int = Field(default=40, ge=1, le=MAX_CYCLES)
    min_idle_after_message_seconds: int = Field(default=15, ge=0, le=3600)
    quiet_hours: QuietHours = Field(default_factory=QuietHours)


class AutoplayConfig(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)
    autoplay: AutoplaySection = Field(default_factory=AutoplaySection)


def _last_message_at(messages: object, owner: str, bot_qq: str, stream_id: str) -> float:
    if not isinstance(messages, list):
        raise ValueError("读取近期私聊消息失败")
    if not messages:
        return 0
    message = messages[-1]
    info = message.get("message_info") if isinstance(message, Mapping) else None
    sender = info.get("user_info") if isinstance(info, Mapping) else None
    if (not isinstance(message, Mapping) or message.get("platform") != "qq" or message.get("session_id") != stream_id
            or not isinstance(info, Mapping) or info.get("group_info") or not isinstance(sender, Mapping)
            or sender.get("user_id") not in (owner, bot_qq)):
        raise ValueError("近期消息不属于已核验的主人私聊")
    raw = message.get("timestamp")
    value = float(raw) if isinstance(raw, str) else raw
    if not timestamp(value) or value == 0:
        raise ValueError("近期私聊消息缺少发送时间")
    return float(value)


def _intent(state: AutoplayState) -> str:
    goal = json.dumps(state.goal, ensure_ascii=False)
    return (
        f"这是 Shapez 自动挂机续跑，cycle {state.cycles_run}/{state.max_cycles}，运行编号 {state.run_id}。\n"
        f"主人设定的目标：{goal}\n"
        "先调用 shapez_autoplay_status。仅当运行编号与周期相同，且 enabled 或 allow_final_cycle 为真时才续跑。"
        "主人有更新的普通私聊请求时，结束这条续跑并优先处理主人消息。"
        "只在主人明确要求开启时调用 shapez_autoplay_start。\n"
        "从实际地图和交付结果接续已有产线。优先使用 shapez_overview → "
        "shapez_simulate_recipe（0ms 黑盒试算配方）→ shapez_place_buildings / shapez_auto_connect / shapez_module → "
        "shapez_predict_flow（0ms 验算）→ shapez_render_area（看图排障）。有已验证的产线就优先复用。\n"
        "本轮专心推进建线和验算。仅在打通一个新里程碑、达成总目标，或遇到必须人工介入的阻塞时，"
        "给主人发一条简短进度。确认达成总目标后调用 shapez_autoplay_stop。"
        "其余时候完成本轮工具调用后安静结束，等待下次自动唤醒。"
    )


class QQBotShapezAutoplayPlugin(MaiBotPlugin):
    """在 MaiBot 已核验的主人私聊中安排 Shapez 续跑。"""

    config_model: ClassVar[type[PluginConfigBase] | None] = AutoplayConfig

    def __init__(self) -> None:
        super().__init__()
        self._task: asyncio.Task[None] | None = None
        self._registered_stream = ""
        self._active = False
        self._planner_busy_until = 0.0
        self._next_check = 0.0
        self._waiting = ""

    @property
    def _config(self) -> AutoplayConfig:
        return cast(AutoplayConfig, self.config)

    @property
    def _state_file(self) -> Path:
        return Path(self.ctx.paths.data_dir) / "autoplay.json"

    def get_components(self) -> list[dict[str, Any]]:
        """由 Host 负责会话白名单，工具参数里的会话字段只用于二次核验。"""
        enabled = self._config.plugin.enabled
        self._registered_stream = AutoplayState.load(self._state_file).stream_id if enabled else ""
        components = super().get_components()
        if not self._registered_stream:
            return [component for component in components if component["type"] != "TOOL"]
        for component in components:
            if component["type"] == "TOOL":
                component["chat_scope"] = "private"
                component["allowed_session"] = [self._registered_stream]
        return components

    async def on_load(self) -> None:
        self._state = AutoplayState.load(self._state_file)
        self._rest_file = self._state_file.parent.with_name("mlj.qqbot-proactive") / "self_state.json"
        validate_bridge_url(self._config.autoplay.bridge_url)
        self._active = self._config.plugin.enabled
        self._waiting = ""
        self._planner_busy_until = 0
        if self._active:
            self._task = asyncio.create_task(self._run(), name="qqbot-shapez-autoplay")

    async def on_unload(self) -> None:
        self._active = False
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            await self.on_unload()
            await self.on_load()

    def _save(self, state: AutoplayState) -> None:
        state.save(self._state_file)
        self._state = state

    async def _owner_target(self) -> tuple[str, str] | None:
        bot_qq = self._config.autoplay.bot_qq
        async with asyncio.timeout(3):
            if not self._active or not bot_qq or await self.ctx.config.get("bot.qq_account", "") != bot_qq:
                return None
            identity = await self.ctx.config.get_plugin(IDENTITY_ID)
            if not isinstance(identity, Mapping):
                return None
            plugin, section = identity.get("plugin"), identity.get("identity")
            owner = section.get("owner_qq") if isinstance(section, Mapping) else None
            if (not isinstance(plugin, Mapping) or plugin.get("enabled") is not True
                    or not isinstance(owner, str) or not owner.isdecimal() or owner == bot_qq):
                return None
            stream = await self.ctx.chat.get_stream_by_user_id(owner, platform="qq")
        if (isinstance(stream, Mapping) and stream.get("platform") == "qq" and not stream.get("group_id")
                and stream.get("user_id") == owner and isinstance(stream.get("stream_id"), str) and stream["stream_id"]):
            return owner, stream["stream_id"]
        return None

    async def _authorized(self, context: Mapping[str, Any]) -> bool:
        if (not self._active or not self._registered_stream or context.get("group_id") or context.get("platform") != "qq"
                or context.get("stream_id") != self._registered_stream):
            return False
        try:
            target = await self._owner_target()
        except Exception as exc:
            self.ctx.logger.warning("Shapez 挂机主人鉴权失败 (%s)", type(exc).__name__)
            return False
        return self._active and target == (context.get("user_id"), self._registered_stream)

    async def _latest_activity(self, target: tuple[str, str]) -> float:
        owner, stream_id = target
        messages = await self.ctx.call_capability(
            "message.get_recent", chat_id=stream_id, limit=1, hours=24,
            filter_mai=False, include_binary_data=False, timeout_ms=3000,
        )
        return _last_message_at(messages, owner, self._config.autoplay.bot_qq, stream_id)

    async def _bind_owner(self, target: tuple[str, str]) -> None:
        owner, stream_id = target
        state = self._state
        if (state.owner_qq, state.stream_id) != target:
            self._save(replace(state, stream_id=stream_id, owner_qq=owner, enabled=False, allow_final_cycle=False,
                               reason="主人私聊已变化，请重新开启挂机。" if state.stream_id else ""))
        # Host 重新读取绑定后才向该私聊注册工具。卸载时会取消等待 RPC 的调度任务。
        async with asyncio.timeout(8):
            result = await self.ctx.call_capability("component.reload_plugin", plugin_name=PLUGIN_ID)
        if not isinstance(result, Mapping) or result.get("success") is not True:
            raise RuntimeError("主人私聊工具重载未确认")

    def _admission_open(self, state: AutoplayState) -> bool:
        config = self._config.autoplay
        now = time.time()
        if not self._active or self._state is not state:
            return False
        if config.quiet_hours.contains(datetime.now().hour):
            self._waiting = "处于挂机静默时段"
            return False
        if resting_until(self._rest_file, now):
            self._waiting = "机器人正在休息"
            return False
        if time.monotonic() < self._planner_busy_until:
            self._waiting = "等待当前私聊处理结束"
            return False
        return True

    async def _run(self) -> None:
        while self._active:
            try:
                async with asyncio.timeout(26):
                    await self._tick()
            except Exception as exc:
                self._waiting = "本次检查失败，等待下次检查"
                self.ctx.logger.warning("Shapez 挂机检查失败 (%s)", type(exc).__name__)
            self._next_check = time.monotonic() + POLL_SECONDS
            await asyncio.sleep(POLL_SECONDS)

    async def _tick(self) -> None:
        state = self._state
        target = await self._owner_target()
        if target is None:
            self._waiting = "等待核验主人私聊"
            return
        if self._state is not state or not self._active:
            return
        if self._registered_stream != target[1] or (state.owner_qq, state.stream_id) != target:
            await self._bind_owner(target)
            return
        if not state.enabled:
            return
        if state.cycles_run >= state.max_cycles:
            self._save(replace(state, enabled=False, reason=LIMIT_REASON))
            return
        now = time.time()
        if now < max(state.last_trigger_at + state.interval_seconds, state.next_retry_at):
            self._waiting = "等待触发间隔或重试时间"
            return
        if not self._admission_open(state):
            return
        idle = self._config.autoplay.min_idle_after_message_seconds
        if time.time() - await self._latest_activity(target) < idle:
            self._waiting = "私聊刚有新消息"
            return
        config = self._config.autoplay
        game = await probe_game(config.bridge_url, config.bridge_token)
        # 探测期间可能收到新消息、停止指令或休息更新，入队前重读私聊和休息状态。
        if self._state is not state or await self._owner_target() != target:
            return
        if time.time() - await self._latest_activity(target) < idle:
            self._waiting = "私聊刚有新消息"
            return
        if not self._admission_open(state):
            return
        if not game.ready:
            await self._record_outage(state, game.summary)
            return
        await self._enqueue(state, game.summary)

    async def _record_outage(self, state: AutoplayState, summary: str) -> None:
        failures = state.probe_failures + 1
        delay = min(900, max(45, state.interval_seconds) * 2 ** min(failures - 1, 5))
        self._save(replace(state, last_game_status=summary, probe_failures=failures, next_retry_at=time.time() + delay))
        self._waiting = "等待 Shapez 游戏连接"
        if failures == 1:
            self.ctx.logger.info("Shapez 挂机等待游戏：%s", summary)
        if failures == PROBE_NOTICE_ATTEMPT:
            # 先保存已达到通知阈值。发送回执超时也不会在下一次重发同一故障。
            async with asyncio.timeout(5):
                receipt = await self.ctx.send.text(
                    f"Shapez 挂机暂停，已连续多次无法进入游戏。{summary}。恢复后会自动续跑。",
                    state.stream_id, return_details=True, sync_to_maisaka_history=True,
                )
            if not isinstance(receipt, Mapping) or receipt.get("sent") is not True:
                self.ctx.logger.warning("Shapez 挂机阻塞通知未收到送达回执")

    async def _enqueue(self, state: AutoplayState, summary: str) -> None:
        cycle = state.cycles_run + 1
        final = cycle == state.max_cycles
        now = time.time()
        admitted = replace(state, enabled=not final, allow_final_cycle=final, cycles_run=cycle, last_trigger_at=now,
                           next_retry_at=0, probe_failures=0, last_game_status=summary, reason=LIMIT_REASON if final else "")
        # RPC 超时或进程中断时，Host 可能已入队。提前占用额度，重启后也不会立刻补发该周期。
        self._save(admitted)
        self._waiting = "已提交续跑周期"
        async with asyncio.timeout(6):
            result = await self.ctx.maisaka.proactive.trigger(state.stream_id, _intent(admitted), reason="Shapez 自动挂机续跑")
        if isinstance(result, Mapping) and result.get("queued") is True:
            self.ctx.logger.info("Shapez 挂机已入队，周期 %s/%s", cycle, state.max_cycles)
        elif self._state is admitted:
            if isinstance(result, Mapping) and (result.get("success") is False or result.get("queued") is False):
                self._save(replace(state, last_game_status=summary, probe_failures=0,
                                   next_retry_at=now + max(45, state.interval_seconds)))
                self._waiting = "Maisaka 拒绝入队，稍后重试"
            else:
                self._waiting = "入队回执不明确，已占用本周期额度"

    @HookHandler("maisaka.planner.before_request", name="qqbot_shapez_autoplay_planner_start", mode=HookMode.OBSERVE)
    async def observe_planner_start(self, session_id: str = "", **kwargs: Any) -> None:
        if self._active and session_id and session_id == self._registered_stream:
            self._planner_busy_until = time.monotonic() + PLANNER_TIMEOUT_SECONDS

    @HookHandler("maisaka.planner.after_response", name="qqbot_shapez_autoplay_planner_end", mode=HookMode.OBSERVE)
    async def observe_planner_end(self, session_id: str = "", output_items: object = None, **kwargs: Any) -> None:
        if self._active and session_id and session_id == self._registered_stream:
            calls_tools = isinstance(output_items, list) and any(
                isinstance(item, Mapping) and item.get("item_type") == "FunctionCallItem" for item in output_items
            )
            # Planner 返回工具调用后可能长时间执行游戏操作，留出一段有上限的等待时间。
            delay = PLANNER_TIMEOUT_SECONDS if calls_tools else self._config.autoplay.min_idle_after_message_seconds
            self._planner_busy_until = time.monotonic() + delay

    def _status(self) -> dict[str, object]:
        state = self._state
        status = {
            "enabled": state.enabled,
            "run_id": state.run_id,
            "cycles_run": state.cycles_run,
            "max_cycles": state.max_cycles,
            "goal": state.goal,
            "interval_seconds": state.interval_seconds,
            "last_trigger_at": datetime.fromtimestamp(state.last_trigger_at).astimezone().isoformat() if state.last_trigger_at else None,
            "next_check_in_seconds": max(0, math.ceil(self._next_check - time.monotonic())) if state.enabled else None,
            "last_game_status": state.last_game_status,
            "allow_final_cycle": state.allow_final_cycle,
            "reason": state.reason or (self._waiting if state.enabled else "等待主人开启挂机"),
        }
        return {"success": True, "content": json.dumps(status, ensure_ascii=False), **status}

    @Tool("shapez_autoplay_start", visibility="visible", description="仅在主人明确要求时开启 Shapez 自动挂机。已开启时查询现有运行，不重置进度。", parameters={
        "goal": {"type": "string", "maxLength": MAX_GOAL_LENGTH, "description": "主人希望完成的 Shapez 目标，省略时推进当前主线"},
        "interval_seconds": {"type": "integer", "minimum": MIN_INTERVAL, "maximum": MAX_INTERVAL, "description": "两次入队的最短间隔"},
        "max_cycles": {"type": "integer", "minimum": 1, "maximum": MAX_CYCLES, "description": "本次挂机最多续跑的周期数"},
    })
    async def start_autoplay(self, goal: str = "", interval_seconds: int | None = None, max_cycles: int | None = None, **context: Any) -> dict[str, object]:
        if not await self._authorized(context):
            return {"success": False, "content": DENIED}
        if self._state.enabled:
            return self._status()
        config = self._config.autoplay
        interval = config.default_interval_seconds if interval_seconds is None else interval_seconds
        maximum = config.default_max_cycles if max_cycles is None else max_cycles
        if (not isinstance(goal, str) or len(goal.strip()) > MAX_GOAL_LENGTH or type(interval) is not int
                or not MIN_INTERVAL <= interval <= MAX_INTERVAL or type(maximum) is not int or not 1 <= maximum <= MAX_CYCLES):
            return {"success": False, "content": "请检查目标长度、周期秒数与最多周期数。"}
        state = self._state
        self._save(AutoplayState(enabled=True, owner_qq=state.owner_qq, stream_id=state.stream_id, run_id=uuid4().hex,
                                 goal=goal.strip() or DEFAULT_GOAL, interval_seconds=interval, max_cycles=maximum))
        self._waiting = "等待首次挂机检查"
        return self._status()

    @Tool("shapez_autoplay_stop", visibility="visible", description="立即停止后续 Shapez 挂机周期。达成主人设定的总目标时也可调用。", parameters={
        "reason": {"type": "string", "maxLength": MAX_REASON_LENGTH, "description": "简短停止原因"},
    })
    async def stop_autoplay(self, reason: str = "", **context: Any) -> dict[str, object]:
        if not await self._authorized(context):
            return {"success": False, "content": DENIED}
        if not isinstance(reason, str) or len(reason.strip()) > MAX_REASON_LENGTH:
            return {"success": False, "content": "请填写简短的停止原因。"}
        self._save(replace(self._state, enabled=False, allow_final_cycle=False, reason=reason.strip() or "挂机已停止。"))
        return self._status()

    @Tool("shapez_autoplay_status", visibility="visible", description="查询 Shapez 挂机是否开启、周期进度、下次检查及上次游戏连接状态。")
    async def autoplay_status(self, **context: Any) -> dict[str, object]:
        if not await self._authorized(context):
            return {"success": False, "content": DENIED}
        return self._status()


def create_plugin() -> MaiBotPlugin:
    return QQBotShapezAutoplayPlugin()
