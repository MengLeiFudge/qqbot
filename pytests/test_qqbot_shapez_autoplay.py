"""Shapez 挂机的隔离测试。能力调用和桥探测都使用替身。"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import asyncio
import json
import time

from maibot_sdk.context import PluginContext, PluginPaths

from qqbot_shapez_autoplay import plugin as autoplay
from qqbot_shapez_autoplay.bridge import GameStatus
from qqbot_shapez_autoplay.state import AutoplayState


class AutoplayTests(IsolatedAsyncioTestCase):
    owner = "123456789"
    bot = "987654321"
    session = "qq-owner-session"
    context = {"platform": "qq", "user_id": owner, "stream_id": session}

    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.paths = PluginPaths(self.root / autoplay.PLUGIN_ID, self.root / "runtime")
        self.private_target = self.session
        self.message_at = time.time() - 120
        self.last_trigger = None
        self.trigger_count = 0
        self.notice_count = 0
        self.reload_count = 0
        self.plugin = self.new_plugin()
        AutoplayState(owner_qq=self.owner, stream_id=self.session).save(self.plugin._state_file)
        self.plugin.get_components()
        await self.plugin.on_load()
        # 逐次调用检查器，避免断言依赖真实的 12 秒墙钟。
        task = self.plugin._task
        assert task is not None
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.plugin._task = None
        self.addAsyncCleanup(self.plugin.on_unload)

    def new_plugin(self):
        instance = autoplay.create_plugin()
        instance.set_plugin_config({
            "plugin": {"enabled": True, "config_version": "0.1.0"},
            "autoplay": {"bot_qq": self.bot, "bridge_url": ""},
        })
        instance._set_context(PluginContext(autoplay.PLUGIN_ID, self.rpc, self.paths))
        return instance

    async def rpc(self, method, plugin_id, payload, timeout_ms=None):
        self.assertEqual((method, plugin_id), ("cap.call", autoplay.PLUGIN_ID))
        cap, args = payload["capability"], payload["args"]
        if cap == "config.get":
            return {"success": True, "value": self.bot}
        if cap == "config.get_plugin":
            return {"success": True, "value": {"plugin": {"enabled": True}, "identity": {"owner_qq": self.owner}}}
        if cap == "chat.get_stream_by_user_id":
            return {"success": True, "stream": {"platform": "qq", "user_id": self.owner, "stream_id": self.private_target}}
        if cap == "message.get_recent":
            return {"success": True, "messages": [{"platform": "qq", "session_id": self.private_target,
                "message_info": {"user_info": {"user_id": self.owner}}, "timestamp": self.message_at}]}
        if cap == "maisaka.proactive.trigger":
            self.trigger_count += 1
            self.last_trigger = args
            return {"success": True, "queued": True}
        if cap == "component.reload_plugin":
            self.reload_count += 1
            return {"success": True}
        if cap == "send.text":
            self.notice_count += 1
            self.assertEqual(args["stream_id"], self.session)
            return {"success": True, "sent": True}
        self.fail(f"unexpected capability {cap}")

    async def test_host_scope_and_identity_recheck(self):
        tools = [cmp for cmp in self.plugin.get_components() if cmp["type"] == "TOOL"]
        self.assertEqual(len(tools), 3)
        for component in tools:
            self.assertEqual(component["allowed_session"], [self.session])
            self.assertEqual(component["chat_scope"], "private")
        self.assertFalse((await self.plugin.start_autoplay(**{**self.context, "user_id": "100001"}))["success"])
        self.assertFalse((await self.plugin.start_autoplay(**self.context, group_id="12345"))["success"])
        self.private_target = "another-session"
        self.assertFalse((await self.plugin.start_autoplay(**self.context))["success"])
        await self.plugin._tick()
        self.assertEqual(self.reload_count, 1)
        self.assertEqual(AutoplayState.load(self.plugin._state_file).stream_id, "another-session")

    async def test_cycle_cap_and_restart(self):
        started = await self.plugin.start_autoplay("里程碑 4", max_cycles=1, **self.context)
        self.assertTrue(started["enabled"])
        await self.plugin._tick()
        assert self.last_trigger is not None
        self.assertEqual(self.last_trigger["stream_id"], self.session)
        self.assertIn("cycle 1/1", self.last_trigger["intent"])
        self.assertIn("shapez_simulate_recipe", self.last_trigger["intent"])
        self.assertIn("安静结束", self.last_trigger["intent"])
        self.assertEqual(self.notice_count, 0)
        await self.plugin._tick()
        self.assertEqual(self.trigger_count, 1)
        state = AutoplayState.load(self.plugin._state_file)
        self.assertFalse(state.enabled)
        self.assertTrue(state.allow_final_cycle)
        self.assertEqual(state.cycles_run, 1)
        self.assertGreater(state.last_trigger_at, 0)
        reloaded = self.new_plugin()
        reloaded.get_components()
        await reloaded.on_load()
        self.addAsyncCleanup(reloaded.on_unload)
        status = await reloaded.autoplay_status(**self.context)
        self.assertEqual(status["run_id"], started["run_id"])
        self.assertEqual(status["cycles_run"], 1)
        await reloaded.stop_autoplay("主人停止", **self.context)
        self.assertFalse(AutoplayState.load(reloaded._state_file).allow_final_cycle)

    async def test_recent_message_rest_and_interval(self):
        await self.plugin.start_autoplay(max_cycles=2, **self.context)
        self.message_at = time.time()
        await self.plugin._tick()
        self.assertEqual(self.trigger_count, 0)
        self.message_at -= 120
        self.plugin._rest_file.parent.mkdir()
        self.plugin._rest_file.write_text(json.dumps({"resting": True, "expires_at": time.time() + 300}), encoding="utf-8")
        await self.plugin._tick()
        self.assertEqual(self.trigger_count, 0)
        self.plugin._rest_file.write_text(json.dumps({"resting": True, "expires_at": time.time() - 1}), encoding="utf-8")
        await self.plugin._tick()
        await self.plugin._tick()
        self.assertEqual(self.trigger_count, 1)
        self.assertTrue(AutoplayState.load(self.plugin._state_file).enabled)

    async def test_stop_during_probe_discards_inflight_check(self):
        await self.plugin.start_autoplay(**self.context)
        entered, released = asyncio.Event(), asyncio.Event()

        async def probe(*_):
            entered.set()
            await released.wait()
            return GameStatus(True, "ready")

        with patch.object(autoplay, "probe_game", side_effect=probe):
            pending = asyncio.create_task(self.plugin._tick())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                await self.plugin.stop_autoplay(**self.context)
            finally:
                released.set()
                await pending
        self.assertEqual(self.trigger_count, 0)
        self.assertFalse(AutoplayState.load(self.plugin._state_file).enabled)

    async def test_outage_backs_off_and_only_notifies_once(self):
        await self.plugin.start_autoplay(**self.context)
        with patch.object(autoplay, "probe_game", return_value=GameStatus(False, "游戏未连接")) as probe:
            await self.plugin._tick()
            await self.plugin._tick()
            self.assertEqual(probe.await_count, 1)
            self.assertGreater(self.plugin._state.next_retry_at, time.time())
            for _ in range(5):
                self.plugin._save(replace(self.plugin._state, next_retry_at=0))
                await self.plugin._tick()
        self.assertEqual(self.trigger_count, 0)
        self.assertEqual(self.notice_count, 1)
        self.assertEqual((await self.plugin.autoplay_status(**self.context))["last_game_status"], "游戏未连接")
