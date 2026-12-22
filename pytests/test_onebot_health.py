"""只使用临时目录和假发送出口，不导入框架或启动客户端。"""
import asyncio
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / 'plugins/maibot/napcat_adapter'


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


health = load(ADAPTER / 'health.py')
onebot = load(ADAPTER / 'onebot.py')
adapt = onebot.adapt_action
policy = load(ROOT / 'negiqhook/login_policy.py')
prepare = load(ROOT / 'negiqhook/prepare.py')
deploy = load(ROOT / 'scripts/frameworks/deploy_plugins.py')


class OfflineTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        (ROOT / '.codex/tmp').mkdir(parents=True, exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=ROOT / '.codex/tmp')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ids = {key: str(10000 + i) for i, key in enumerate(health.NAMES)}
        self.store = health.HealthStore(self.root, self.ids)

    def tick(self, target, t, kind='ok'):
        return self.store.tick(target, [(t, kind)] if kind else [], t, kind == 'ok')

    def test_concurrent_claim(self):
        self.tick('yelin', 100, 'kicked')
        with ThreadPoolExecutor(3) as pool:
            claimed = list(pool.map(lambda k: self.tick(k, 101), ['yunqi', 'lanling', 'fengling']))
        self.assertEqual(sum(bool(item) for item in claimed), 1)
        self.assertIn('被踢', next(item for item in claimed if item)[1])
        self.assertIsNone(health.HealthStore(self.root, self.ids).tick('yunqi', [(103, 'ok')], 103, True))

    def test_recovery_and_cooldown(self):
        self.tick('lanling', 1, 'offline')
        self.assertIsNone(self.tick('yunqi', 90))
        self.assertEqual(self.tick('yunqi', 91)[0], 'lanling')
        for t in (100, 130, 160):
            self.store.tick('lanling', [(t, 'ok')], t, False)
        self.tick('lanling', 161, 'restricted')
        self.assertIsNone(self.tick('yunqi', 162))
        self.assertIn('受限', self.tick('yunqi', 1891)[1])
        self.assertIsNone(self.tick('yunqi', 4000))

    def test_short_disconnect_and_crash(self):
        self.tick('fengling', 5, 'lost')
        self.tick('fengling', 70)
        self.assertIsNone(self.tick('yunqi', 110))
        self.assertIsNone(self.tick('yunqi', 159))
        self.assertIn('最后在线', self.tick('yunqi', 160)[1])

    def test_pause_once(self):
        marker = self.root / 'napcat/data/login-pause' / (self.ids['fengling'] + '.txt')
        marker.parent.mkdir(parents=True)
        now = 1700000000
        marker.write_text(datetime.fromtimestamp(now).astimezone().isoformat(), encoding='utf-8-sig')
        self.assertIn('扫码已暂停', self.tick('yunqi', now + 1)[1])
        self.assertIsNone(self.tick('lanling', now + 2))
        self.assertIsNone(self.tick('yunqi', now + 3))

    def test_pause_preserves_restriction(self):
        self.tick('yelin', 100, 'restricted')
        self.tick('yelin', 101, 'pause')
        text = self.tick('yunqi', 102)[1]
        self.assertIn('受限', text)
        self.assertIn('扫码已暂停', text)
        self.tick('yelin', 103)
        self.tick('yelin', 2000)
        self.tick('yelin', 2001, 'notice')
        self.assertIsNone(self.tick('yunqi', 2002))

    def test_signals(self):
        for notice in ['bot_offline', 'offline']:
            self.assertEqual(health.signal({'post_type': 'notice', 'notice_type': notice, 'info': '违规限制'}), 'restricted')
        self.assertFalse(health.signal({'post_type': 'message', 'notice_type': 'offline'}))
        self.assertEqual(health.signal({'post_type': 'meta_event', 'meta_event_type': 'heartbeat',
                                        'status': {'online': False, 'good': True}}), 'offline')

    async def test_send_to_configured_owner(self):
        instance = self.root / 'maibot-yunqi'
        owner = instance / 'plugins/qqbot_identity/config.toml'
        owner.parent.mkdir(parents=True)
        owner.write_text('[identity]\nowner_qq="99999"', encoding='utf-8')
        manifest = self.root / 'napcat/accounts.json'
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({'accounts': [{'target': k, 'qq': q, 'oneBotPort': 3000}
                                                      for k, q in self.ids.items()]}), encoding='utf-8')
        transport = SimpleNamespace(call_action=AsyncMock(return_value={'status': 'ok', 'retcode': 0}))
        monitor = health.HealthMonitor(transport, Mock())
        self.tick('yelin', 500, 'notice')
        monitor.online = True
        monitor.events = [(501, 'ok')]
        with patch.object(health, 'time', SimpleNamespace(time=lambda: 501)), patch.object(
            asyncio, 'sleep', side_effect=asyncio.CancelledError
        ), self.assertRaises(asyncio.CancelledError):
            await monitor._run(instance, 'yunqi', SimpleNamespace(port=3000, connection_id='yunqi'))
        transport.call_action.assert_awaited_once()
        action, params = transport.call_action.await_args.args
        self.assertEqual((action, params['user_id']), ('send_private_msg', 99999))
        self.assertIn('夜凛', params['message'][0]['data']['text'])
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT result FROM health WHERE target='yelin'").fetchone()[0], 'sent')
        owner.write_text('[identity]\nowner_qq=""', encoding='utf-8')
        self.assertFalse(monitor._owner(instance, self.ids))

    def test_login_policy(self):
        state = policy.LoginState()
        action, state = state.transition('need_qr', 100)
        self.assertEqual(action, 'allow_once')
        self.assertEqual(state.transition('network_loss', 101), ('reconnect', state))
        action, state = state.transition('need_qr', 102)
        self.assertEqual(action, 'stop')
        self.assertEqual(state.transition('manual_resume', 1001)[0], 'stop')
        self.assertEqual(state.transition('manual_resume', 1002)[0], 'ready')
        for reason in ['restricted', 'kicked']:
            blocked = state.transition(reason, 103)[1]
            self.assertEqual(blocked.transition('network_loss', 9999)[0], 'stop')

    def test_qr_budget_survives_restart(self):
        directory = self.root / 'negiqhook/data'
        now = 1700000000
        qq = self.ids['lanling']
        self.assertEqual(policy.record_event(directory, qq, 'need_qr', now), 'allow_once')
        self.assertEqual(policy.record_event(directory, qq, 'network_loss', now+1), 'reconnect')
        self.assertEqual(policy.record_event(directory, qq, 'need_qr', now+2), 'stop')
        self.assertEqual(policy.record_event(directory, qq, 'manual_resume', now+901), 'stop')
        self.assertIn('扫码已暂停', self.tick('yunqi', now+3)[1])
        self.assertEqual(policy.record_event(directory, qq, 'manual_resume', now+902), 'ready')

    def test_unauthorized_sender(self):
        self.tick('lanling', 15, 'notice')
        self.assertIsNone(self.store.tick('yunqi', [], 20, True))
        self.assertIsNone(self.store.tick('yunqi', [(21, 'ok')], 21, False))
        self.assertIsNone(self.store.tick('yunqi', [(22, 'lost')], 22, True))
        self.assertEqual(self.tick('fengling', 25)[0], 'lanling')

    def test_actions(self):
        original = {'message': [{'type': 'node'}]}
        for action, params in [('delete_group_file', {}), ('send_private_forward_msg', original)]:
            self.assertEqual(adapt('napcat', action, params), (action, params))
        self.assertEqual(adapt('negiqhook', 'delete_group_file', {})[0], 'del_group_file')
        self.assertEqual(adapt('negiqhook', 'send_group_forward_msg', original)[1]['messages'], original['message'])
        self.assertEqual(adapt('negiqhook', 'get_forward_msg', {'message_id':'resource'})[1], {'id':'resource'})

    def test_member_mute(self):
        data = [{'shut_up_remaining': 42, 'shut_up_timestamp': 42}, {'shut_up_remaining': 0}]
        response = {'status': 'ok', 'data': data}
        onebot.adapt_response('napcat', 'get_group_member_list', response, 1234)
        self.assertEqual(data[0]['shut_up_timestamp'], 42)
        onebot.adapt_response('negiqhook', 'get_group_member_list', response, 1234)
        self.assertEqual([row['shut_up_timestamp'] for row in data], [1276, 0])

    def test_deploy_sources(self):
        accounts, manifest = deploy.load_deployment()
        layouts = dict(prepare.profiles(deploy.ACCOUNTS))
        self.assertEqual(len(layouts), 4)
        for account in accounts:
            files = deploy.plugin_sources(account, manifest)
            for module in ('health', 'onebot', 'transport', 'config'):
                source = files[Path(f'napcat_adapter/{module}.py')]
                self.assertTrue(source.is_file())
            self.assertIn('self._health.observe', files[Path('napcat_adapter/transport.py')].read_text('utf-8'))
            profile = layouts[account['target']]
            self.assertFalse(profile['loginEnabled'])
            self.assertEqual(profile['network']['onebot']['networks'][0]['port'], account['oneBotPort'])


if __name__ == '__main__':
    unittest.main()
