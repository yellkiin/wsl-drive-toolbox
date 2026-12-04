import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from toolbox import windows_proxy as desktop


class WindowsProxyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'settings.json'
        self.values = {name: ['http://127.0.0.1:18001', 2] for name in desktop.KEYS}
        self.candidate = dict(address='0.0.0.0', host='172.20.0.1', port=18002, protocol='http')
        for target, options in [
            ('settings_path', dict(return_value=self.path)),
            ('read_environment', dict(side_effect=lambda **kw: dict(self.values))),
            ('write_environment', dict(side_effect=self.write)),
            ('notify_environment', dict(return_value=True)),
        ]:
            item = patch.object(desktop, target, **options)
            item.start()
            self.addCleanup(item.stop)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)

    def write(self, values):
        self.values = dict(values)

    def test_windows_listener_address_and_socks_dns(self):
        upstream, url = desktop.endpoint(self.candidate)
        self.assertEqual(upstream['host'], '127.0.0.1')
        self.assertEqual(url, 'http://127.0.0.1:18002')
        _, url = desktop.endpoint(dict(self.candidate, address='::', protocol='socks5'))
        self.assertEqual(url, 'socks5h://[::1]:18002')

    def test_sync_retry_and_restore_preserve_original_type_and_missing_values(self):
        self.values['ALL_PROXY'] = None
        original = dict(self.values)
        with patch.object(desktop.wsl_agent, 'network_test', return_value={'ok': True}):
            desktop.sync(self.candidate)
            desktop.sync(self.candidate)
        self.assertEqual(self.values['HTTP_PROXY'], ['http://127.0.0.1:18002', 1])
        desktop.restore()
        self.assertEqual(self.values, original)
        self.assertFalse(self.path.with_name('windows-proxy-backup.json').exists())

    def test_failed_test_never_writes_registry_or_backup(self):
        with patch.object(desktop.wsl_agent, 'network_test', return_value={'ok': False}):
            with self.assertRaises(RuntimeError):
                desktop.sync(self.candidate)
        desktop.write_environment.assert_not_called()
        self.assertFalse(self.path.with_name('windows-proxy-backup.json').exists())

    def test_partial_write_is_compensated(self):
        original = dict(self.values)
        with patch.object(desktop.wsl_agent, 'network_test', return_value={'ok': True}), \
             patch.object(desktop, 'write_environment', side_effect=[OSError('write'), None]) as write:
            with self.assertRaises(OSError):
                desktop.sync(self.candidate)
        self.assertEqual(write.call_args.args[0], original)
        self.assertFalse(self.path.with_name('windows-proxy-backup.json').exists())

    def test_restore_preserves_external_changes(self):
        with patch.object(desktop.wsl_agent, 'network_test', return_value={'ok': True}):
            desktop.sync(self.candidate)
        self.values['HTTP_PROXY'] = ['http://elsewhere:8080', 1]
        with self.assertRaises(RuntimeError):
            desktop.restore()
        self.assertEqual(self.values['HTTP_PROXY'][0], 'http://elsewhere:8080')

    def test_diagnostics_redacts_credentials_and_reports_403_without_login_claim(self):
        with patch.object(desktop.gateway, 'open_tunnel'), \
             patch.object(desktop.wsl_agent, 'tls_get', return_value=403):
            result = desktop.check()['message']
        self.assertIn('auth.openai.com · HTTPS 403', result)
        self.assertIn('登录状态需在应用中确认', result)
        self.values['HTTP_PROXY'] = ['http://person:secret@localhost:18001', 1]
        with patch.object(desktop.gateway, 'open_tunnel'), patch.object(desktop.wsl_agent, 'tls_get', return_value=200):
            self.assertNotIn('secret', desktop.check()['message'])
