"""用隔离 QQ 发送出口核对普通回复和后续自然段。"""
from asyncio import timeout, to_thread
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import src

if src.__file__ is None or (Path(src.__file__).resolve().parents[1] / '.qqbot-release.json').exists():
    raise RuntimeError('请在独立临时目录运行分段检查，使用新配置和空数据库。')


from maibot_sdk.context import PluginContext
from napcat_adapter.codecs.outbound.message_codec import NapCatOutboundCodec

from qqbot_proactive import plugin as proactive
from qqbot_proactive.followup import Decision
from qqbot_proactive.plugin import QQBotProactivePlugin, Schedule
from qqbot_reply_timing import plugin as timing
from qqbot_reply_timing.reply_split import split_reply
from src.chat.message_receive.message import SessionMessage
from src.chat.utils import utils as chat_utils
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    AtComponent, ForwardNodeComponent, MessageSequence, ReplyComponent, TextComponent,
)
from src.common.data_models.reply_generation_data_models import ReplyGenerationResult
from src.core.tooling import ToolInvocation
from src.maisaka.builtin_tool import reply
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.platform_io.drivers.base import PlatformIODriver
from src.platform_io.manager import PlatformIOManager
from src.platform_io.types import DeliveryReceipt, DeliveryStatus, DriverDescriptor, DriverKind, RouteBinding, RouteKey
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult
from src.services import send_service


class ShortReplyTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.account = '1443944862'
        self.scope = 'yunqi'
        self.session_id = 'isolated-session'
        self.clock = 100.0
        self.wall_clock = 1_800_000_000.0
        self.new_messages = 0
        self.count_queries = []
        self.waits = []
        self.deliveries = []
        self.fail_at = 0
        self.stored = {}
        self.history = []
        self.text = (
            '先确认文件能打开，中文 API Key 中文照常保留。也核对一下不同设备的显示结果，看看文件大小和数字是否一致。'
            '\n\n接下来补上核对结果和操作步骤，把需要改的文件列出来。最后再按原来的顺序逐项检查，确保需要保留的内容都在。'
        )
        self.timer = timing.QQBotReplyTimingPlugin()
        self.timer.set_plugin_config({'plugin': {'enabled': True, 'config_version': '0.1.0'}})
        self.timer._set_context(PluginContext('mlj.qqbot-reply-timing', self.rpc))
        await self.timer.on_load()
        self.addAsyncCleanup(self.timer.on_unload)
        self.source = SessionMessage(message_id='source-1', platform='qq', timestamp=datetime.fromtimestamp(self.wall_clock))
        self.source.session_id = self.session_id
        self.source.raw_message = MessageSequence([TextComponent('隔离消息')])
        self.source.message_info = MessageInfo(user_info=UserInfo(user_id='123456789', user_nickname='隔离用户'))
        stream = SimpleNamespace(session_id=self.session_id, platform='qq', account_id=self.account,
                                 user_id='123456789', group_id='', group_name='', context=None)
        runtime = SimpleNamespace(session_id=self.session_id, chat_stream=stream, _chat_history=[],
                                  log_prefix='[隔离验证]', find_source_message_by_id=lambda _: self.source,
                                  _update_stage_status=lambda *args: None)
        self.context = BuiltinToolRuntimeContext(None, runtime)
        broker = PlatformIOManager()
        owner = self

        class CaptureDriver(PlatformIODriver):
            async def start(self):
                pass

            async def stop(self):
                pass

            async def send_message(self, message, route_key, metadata=None):
                owner.deliveries.append((message, route_key))
                index = len(owner.deliveries)
                return DeliveryReceipt(
                    internal_message_id=message.message_id, external_message_id=f'qq-{index}', route_key=route_key,
                    status=DeliveryStatus.FAILED if owner.fail_at == index else DeliveryStatus.SENT,
                    driver_id=self.driver_id, driver_kind=DriverKind.PLUGIN,
                )

        driver = CaptureDriver(DriverDescriptor(driver_id='isolated-napcat', kind=DriverKind.PLUGIN,
                                                platform='qq', account_id=self.account, scope=self.scope))
        broker.register_driver(driver)
        broker.bind_send_route(RouteBinding(route_key=RouteKey('qq', self.account, self.scope),
                                            driver_id=driver.driver_id, driver_kind=DriverKind.PLUGIN))
        stack = ExitStack()
        self.addCleanup(stack.close)
        for obj, key, value in (
            (timing, 'time', SimpleNamespace(monotonic=lambda: self.clock, time=lambda: self.wall_clock)),
            (timing, 'asyncio', SimpleNamespace(sleep=self.sleep, timeout=timeout, to_thread=to_thread)),
            (send_service, 'asyncio', SimpleNamespace(sleep=self.sleep)),
            (send_service, '_get_runtime_manager', lambda: self),
            (self.context, 'get_runtime_manager', lambda: self),
            (send_service, '_chat_manager', SimpleNamespace(get_session_by_session_id=lambda _: stream)),
            (send_service, 'get_platform_io_manager', lambda: broker),
            (broker, 'ensure_send_pipeline_ready', AsyncMock()),
            (send_service, '_store_sent_message', self.store),
            (send_service, '_notify_memory_automation_on_message_sent', AsyncMock()),
            (send_service, '_sync_sent_message_to_maisaka_history', self.sync_history),
            (send_service, '_record_sent_emoji_usage', Mock()),
            (send_service, '_dispatch_adapter_callbacks', AsyncMock()),
            (reply.replyer_manager, 'get_replyer', lambda **kwargs: SimpleNamespace(generate_reply_with_context=self.generate)),
            (send_service.global_config.response_post_process, 'typing_speed', 0.2),
            (chat_utils.global_config.response_post_process, 'enable_response_post_process', True),
            (chat_utils.global_config.response_splitter, 'enable', True),
            (reply.config_module.global_config.experimental, 'enable_rich_reply', False),
        ):
            stack.enter_context(patch.object(obj, key, value))
        await self.timer.receive(message={'platform': 'qq', 'session_id': self.session_id, 'message_id': 'source-1'})
        await self.timer.prepare(session_id=self.session_id, item_schema_version=1, reply_message_id='source-1', items=[])
        self.clock += 0.1

    async def rpc(self, method, plugin_id, payload, **kwargs):
        cap, args = payload['capability'], payload['args']
        if cap == 'config.get':
            values = {'response_post_process.typing_speed': 0.2, 'bot.qq_account': self.account}
            return {'success': True, 'value': values[args['key']]}
        if cap == 'config.get_plugin':
            return {'success': True, 'value': {'napcat_server': {'connection_id': self.scope}}}
        if cap == 'message.get_by_id':
            mid = args['message_id']
            saved = self.source if mid == self.source.message_id else self.stored.get(mid)
            message = {
                'platform': saved.platform, 'session_id': saved.session_id, 'message_id': mid,
                'timestamp': str(saved.timestamp.timestamp()),
            } if saved else None
            return {'success': True, 'message': message}
        if cap == 'message.count_new':
            self.count_queries.append((args['chat_id'], float(args['since'])))
            return {'success': True, 'count': self.new_messages}
        if cap == 'send.text':
            from src.plugin_runtime.capabilities.core import RuntimeCoreCapabilityMixin
            result = await RuntimeCoreCapabilityMixin._cap_send_text(self, plugin_id, cap, args)
            return {'success': True, 'value': result, **result}
        if cap == 'api.call':
            return {'success': True, 'value': {'stale': True, 'queued': True}}
        raise AssertionError(cap)

    @staticmethod
    def _build_send_result(args, message=None, **kwargs):
        return {'sent': message is not None, 'message_id': message.message_id if message else None}

    async def sleep(self, seconds):
        self.waits.append(seconds)
        self.clock += seconds
        self.wall_clock += seconds

    async def store(self, message):
        self.stored[message.message_id] = message

    def sync_history(self, message, **kwargs):
        self.history.append(message.processed_plain_text)

    async def invoke_hook(self, name, **kwargs):
        handlers = {
            'maisaka.reply.before_post_process': [self.timer.prepare_reply_breaks],
            'send_service.after_build_message': [self.timer.prepare_segment],
            'send_service.before_send': [self.timer.prepare_route, self.timer.keep_approved_emoji, self.timer.before_send],
            'send_service.after_send': [self.timer.after_send],
        }.get(name, [])
        for handler in handlers:
            result = await handler(**kwargs)
            if result.get('action') == 'abort':
                return HookDispatchResult(name, kwargs, aborted=True)
            kwargs = result.get('modified_kwargs', kwargs)
        return HookDispatchResult(name, kwargs)

    async def generate(self, **kwargs):
        result = ReplyGenerationResult(success=True)
        result.completion.response_text = self.text
        return True, result

    async def send_reply(self, **arguments):
        result = await reply.handle_tool(self.context, ToolInvocation(tool_name='reply', call_id='isolated-call',
            arguments={'msg_id': 'source-1', 'set_quote': False, **arguments}))
        task = self.timer._segment_tasks.get(self.session_id)
        if task is not None:
            await task
        return result

    async def test_first_native_then_tail_with_original_route_timing_and_receipt_ids(self):
        self.source.timestamp = datetime.fromtimestamp(self.wall_clock - 30)
        self.new_messages = 6
        with patch.object(chat_utils, 'split_into_sentences_w_remove_punctuation',
                          side_effect=AssertionError('原生分段被调用')):
            result = await self.send_reply()
        expected = self.text.split('\n\n')
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(result.structured_content['reply_segments'], expected[:1])
        self.assertEqual([
            ''.join(part.text for part in msg.raw_message.components if isinstance(part, TextComponent))
            for msg, _ in self.deliveries
        ], expected)
        self.assertTrue(all(route == RouteKey('qq', self.account, self.scope) for _, route in self.deliveries))
        self.assertEqual(list(self.stored), ['qq-1', 'qq-2'])
        self.assertEqual(self.history, [f'[回复消息] {expected[0]}', expected[1]])
        self.assertTrue(self.deliveries[0][0].reply_to)
        self.assertIsNone(self.deliveries[1][0].reply_to)
        self.assertEqual([
            [part.target_message_id for part in msg.raw_message.components if isinstance(part, ReplyComponent)]
            for msg, _ in self.deliveries
        ], [['source-1'], []])
        self.assertEqual(self.count_queries, [(self.session_id, self.source.timestamp.timestamp())])
        self.assertEqual(len(self.waits), 2)
        self.assertAlmostEqual(self.waits[0], timing.normal_delay(expected[0], 0.2) - 0.1)
        self.assertAlmostEqual(self.waits[1], timing.normal_delay(expected[1], 0.2))

    async def test_five_new_messages_keep_old_reply_unquoted(self):
        self.source.timestamp = datetime.fromtimestamp(self.wall_clock - 90)
        self.new_messages = 5
        result = await self.send_reply(set_quote=True)
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(self.history, self.text.split('\n\n'))
        self.assertEqual(self.count_queries, [(self.session_id, self.source.timestamp.timestamp())])

    async def test_reply_younger_than_thirty_seconds_skips_count_and_quote(self):
        self.source.timestamp = datetime.fromtimestamp(self.wall_clock - 10)
        self.new_messages = 12
        result = await self.send_reply(set_quote=True)
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(self.history, self.text.split('\n\n'))
        self.assertEqual(self.count_queries, [])

    async def test_thirty_seconds_can_elapse_during_first_segment_wait(self):
        self.source.timestamp = datetime.fromtimestamp(self.wall_clock - 29.9)
        self.new_messages = 6
        result = await self.send_reply()
        self.assertTrue(result.success, result.error_message)
        self.assertTrue(any(isinstance(part, ReplyComponent) for part in self.deliveries[0][0].raw_message.components))
        self.assertEqual(self.count_queries, [(self.session_id, self.source.timestamp.timestamp())])

    async def test_short_sentence_with_commas_is_sent_as_one_message(self):
        self.text = '刚记清楚氢氖碳氩，结果又多了几个新名字，背元素周期表都没这么累。'
        result = await self.send_reply()
        self.assertTrue(result.success)
        self.assertEqual([msg.processed_plain_text for msg, _ in self.deliveries], [self.text])

    async def test_short_paragraphs_can_be_sent_as_separate_messages(self):
        first, second = '文件已经核对。', '我晚点再发操作步骤。'
        self.text = f'{first}\n\n{second}'
        result = await self.send_reply()
        self.assertTrue(result.success)
        self.assertEqual([msg.processed_plain_text for msg, _ in self.deliveries], [first, second])

    async def test_dense_reply_is_one_message(self):
        self.text = '先下载文件。接着检查版本。运行安装程序。最后确认日志。'
        result = await self.send_reply()
        self.assertTrue(result.success)
        self.assertEqual([msg.processed_plain_text for msg, _ in self.deliveries], [self.text])

    async def test_long_reply_is_one_forward_and_retains_full_text(self):
        self.source.timestamp = datetime.fromtimestamp(self.wall_clock - 90)
        self.new_messages = 20
        self.text = '\n\n'.join(f'{i}. {self.text}' for i in range(8))
        result = await self.send_reply(set_quote=True)
        self.assertTrue(result.success)
        self.assertEqual(len(self.deliveries), 1)
        message, route = self.deliveries[0]
        self.assertEqual(route, RouteKey('qq', self.account, self.scope))
        self.assertEqual(len(message.raw_message.components), 1)
        card = message.raw_message.components[0]
        self.assertIsInstance(card, ForwardNodeComponent)
        self.assertEqual(card.forward_components[0].user_id, self.account)
        self.assertEqual(card.forward_components[0].content[0].text, self.text)
        codec = NapCatOutboundCodec()
        wire_message = send_service.serialize_session_message(message)
        action, params = codec.build_outbound_action(wire_message, {'target_user_id': self.account})
        self.assertEqual(action, 'send_private_forward_msg')
        self.assertEqual(params['message'][0]['data']['content'], [{'type': 'text', 'data': {'text': self.text}}])
        wire_message['message_info']['group_info'] = {'group_id': '12345'}
        action, params = codec.build_outbound_action(wire_message, {})
        self.assertEqual(action, 'send_group_forward_msg')
        self.assertEqual(params['group_id'], '12345')
        self.assertEqual(params['message'][0]['data']['content'], [{'type': 'text', 'data': {'text': self.text}}])
        self.assertEqual(self.history, [self.text])
        self.assertEqual(list(self.stored), ['qq-1'])
        self.assertLessEqual(self.waits[0], timing.FOLDED_TYPING_LIMIT)

    async def test_rich_reply_omits_unapproved_sticker_and_keeps_text_and_mentions(self):
        message = {'platform': 'qq', 'raw_message': [
            {'type': 'text', 'data': '我看到了。'},
            {'type': 'at', 'data': '123456789'},
            {'type': 'image', 'hash': 'photo'},
            {'type': 'emoji', 'hash': 'approved'},
            {'type': 'emoji', 'hash': 'unapproved'},
        ]}
        index = Mock()
        index.read_text.return_value = (
            '{"categories":{"happy":{}},"images":[{"category":"happy","sha256":"approved"}]}'
        )
        with patch.object(timing, 'MEME_INDEX', index):
            result = await self.timer.keep_approved_emoji(message)
            self.assertEqual(result['modified_kwargs']['message']['raw_message'], message['raw_message'][:-1])
            result = await self.timer.keep_approved_emoji({'platform': 'qq', 'raw_message': message['raw_message'][-1:]})
            self.assertEqual(result['action'], 'abort')

    async def test_activity_share_requires_fresh_success_and_allows_new_chat(self):
        plugin = QQBotProactivePlugin()
        plugin.set_plugin_config({
            'plugin': {'enabled': True, 'config_version': '0.1.0'},
            'proactive': {'bot_qq': self.account},
        })
        plugin._schedule = Schedule(stream_id=self.session_id, pending_since=self.wall_clock)
        plugin._share_ready_since = 0.0
        plugin._day_plan = None
        plugin._private_stream = AsyncMock(return_value=('123456789', self.session_id))

        def fact(mid, qq, sent_at, **extra):
            return {
                'message_id': mid, 'session_id': self.session_id, 'platform': 'qq',
                'timestamp': sent_at, 'message_info': {'user_info': {'user_id': qq}}, **extra,
            }
        old = fact('old', '123456789', self.wall_clock - 90)
        sent = fact('sent', self.account, self.wall_clock - 80, reply_to='old')
        new = fact('new', '123456789', self.wall_clock + 2)
        async def rpc(method, plugin_id, payload, **kwargs):
            if payload['capability'] == 'message.get_by_id':
                target = {m['message_id']: m for m in (old, sent, new)}[payload['args']['message_id']]
                return {'success': True, 'message': target}
            raise AssertionError(payload['capability'])
        plugin._set_context(PluginContext('mlj.qqbot-proactive', rpc))
        outbound = {'platform': 'qq', 'session_id': self.session_id}
        self.assertEqual((await plugin.guard_activity_share(outbound, 'old'))['action'], 'abort')
        self.assertEqual((await plugin.guard_activity_share(outbound, 'sent'))['action'], 'abort')
        self.assertEqual((await plugin.guard_activity_share(outbound, 'new'))['action'], 'continue')

        async def record(name, seconds, success=True):
            await plugin.prepare_schedule(session_id=self.session_id, item_schema_version=1, items=[{
                'item_type': 'FunctionCallOutputItem', 'tool_name': name, 'output': '工具结果', 'success': success,
                'meta': {'timestamp': datetime.fromtimestamp(self.wall_clock + seconds).isoformat()},
            }])

        await record('bilibili_search', 1)
        await record('bilibili_watch', -60)
        await record('lanling_write_file', 2, success=False)
        self.assertEqual((await plugin.guard_activity_share(outbound, 'sent'))['action'], 'abort')
        await record('bilibili_watch', 2)
        self.assertEqual((await plugin.guard_activity_share(outbound, 'sent'))['action'], 'continue')
        self.assertEqual((await plugin.guard_activity_share(outbound, 'old'))['action'], 'abort')

    async def test_check_in_uses_send_without_waiting_for_proactive_queue(self):
        plugin = QQBotProactivePlugin()
        plugin.set_plugin_config({
            'plugin': {'enabled': True, 'config_version': '0.1.0'},
            'proactive': {'bot_qq': self.account},
        })
        plugin._state_path = Path('unused-schedule.json')
        owner_qq = '123456789'
        now = datetime(2026, 11, 26, 14).timestamp()
        recent = {
            'message_id': 'previous', 'session_id': self.session_id, 'platform': 'qq',
            'timestamp': now - 18 * 3600, 'message_info': {'user_info': {'user_id': self.account}},
        }
        owner_message = {**recent, 'message_id': 'owner', 'message_info': {'user_info': {'user_id': owner_qq}}}
        plugin._schedule = Schedule(
            stream_id=self.session_id, owner_message_id='owner', activity_message_id='previous',
        )
        text = '下午好呀。'
        sent = AsyncMock(side_effect=self.rpc)
        plugin._set_context(PluginContext('mlj.qqbot-proactive', sent))
        consider = AsyncMock(return_value=Decision([], 'check_in', text, 1800))
        with (
            patch.object(plugin, '_current_self_state', return_value=SimpleNamespace(resting=False)),
            patch.object(plugin, '_private_stream', new=AsyncMock(return_value=(owner_qq, self.session_id))),
            patch.object(plugin, '_recent', new=AsyncMock(side_effect=[owner_message, recent, owner_message, recent])),
            patch.object(plugin, '_consider', new=consider),
            patch.object(proactive, 'time', SimpleNamespace(time=lambda: now)),
            patch.object(Schedule, 'save'),
        ):
            await plugin._check_private()
        consider.assert_awaited_once_with(plugin._schedule, owner_qq, self.account, can_check_in=True)
        self.assertEqual([message.processed_plain_text for message, _ in self.deliveries], [text])
        self.assertEqual(self.history, [text])
        self.assertEqual([call.args[2]['capability'] for call in sent.await_args_list], ['send.text'])

    async def test_short_and_attachment_reply_keep_their_whole_content(self):
        self.text = '中文 API Key 中文，数值 3.5 kg。'
        result = await self.send_reply()
        self.assertTrue(result.success)
        self.assertEqual([msg.processed_plain_text for msg, _ in self.deliveries], [self.text])
        self.deliveries.clear()
        self.text = '这是一段包含附件完整说明的文字，先把需要核对的内容和实际会发生的变化集中说明。\n\n下面补上完整的处理步骤和使用范围，接着再标明哪些日期与数字需要回到原始文件核对。'
        with patch.object(reply.config_module.global_config.experimental, 'enable_rich_reply', True):
            result = await self.send_reply(attach_at=[{'user_id': '123456789'}])
        self.assertTrue(result.success)
        self.assertEqual(len(self.deliveries), 1)
        self.assertTrue(any(isinstance(part, AtComponent) for part in self.deliveries[0][0].raw_message.components))

    async def test_first_failure_suppresses_tails(self):
        self.fail_at = 1
        result = await self.send_reply()
        self.assertFalse(result.success)
        self.assertEqual(len(self.deliveries), 1)
        self.assertEqual(self.stored, {})

    async def test_later_failure_stops_remaining_segments(self):
        self.text = '\n\n'.join(
            f'第{i}段包含需要检查的步骤和注意事项。'
            for i in range(3)
        )
        self.fail_at = 2
        result = await self.send_reply()
        self.assertTrue(result.success)
        self.assertEqual(len(self.deliveries), 2)
        self.assertEqual(list(self.stored), ['qq-1'])

    def test_natural_segments_preserve_punctuation_and_structure(self):
        first, second = '先检查中文 API Key 中文和 3.5 kg 的显示格式。', '显示正常就继续。'
        self.assertEqual(split_reply(first + second), (first, second))
        document = first + '\n\n```text\nfoo bar\n```\n\n' + second
        self.assertEqual(split_reply(document), (document,))

    def test_single_newlines_split_short_chat_without_punctuation(self):
        self.assertEqual(split_reply('笑死\n这耳机插反了吧'), ('笑死', '这耳机插反了吧'))
        self.assertEqual(split_reply('笑死\r\n你再看一眼\r\n这耳机插反了吧'), ('笑死', '你再看一眼', '这耳机插反了吧'))
        self.assertEqual(split_reply('刚插上\n结果就断了\n我换个口试试'), ('刚插上\n结果就断了', '我换个口试试'))
        four_lines = '没插稳\n线太短\n桌子太远\n我换一根'
        self.assertEqual(split_reply(four_lines), (four_lines,))
        self.assertEqual(split_reply('笑死\n\n你再看一眼\n这耳机插反了吧'), ('笑死', '你再看一眼\n这耳机插反了吧'))
        self.assertEqual(split_reply('- 检查耳机\n- 检查接口'), ('- 检查耳机\n- 检查接口',))

    def test_continuations_stay_in_the_same_bubble(self):
        text = '刚认清那几个名字。结果又出新版本了。学元素周期表都没这么累。'
        self.assertEqual(split_reply(text), ('刚认清那几个名字。结果又出新版本了。', '学元素周期表都没这么累。'))
        long_sentence = '这句话内有逗号，也有空格 API Key 中文，' * 10 + '最后再说。'
        self.assertEqual(split_reply(long_sentence), (long_sentence,))
