"""Exercise the portable ZIP, update checks, rollback and actual local server restart."""
import hashlib
import io
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import zipfile

import app_update as update
from engine import VERSION
import runtime_config
from scripts.build_release import build
import webui
import workflow


def release_for(data, version=VERSION):
    return update.Release(version, len(data), hashlib.sha256(data).hexdigest())


def metadata(version='99.1.0'):
    return {'tag_name': 'v' + version, 'draft': False, 'prerelease': False, 'assets': [
        {'name': update.ASSET, 'size': 100, 'state': 'uploaded', 'digest': 'sha256:' + 'a' * 64,
         'browser_download_url': 'https://example.invalid/wrong-source'}]}


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / '便携 测试'
        self.root.mkdir()

    def test_version_comparison_and_fixed_download_origin(self):
        self.assertGreater(update.version_key('0.10.0'), update.version_key('0.9.9'))
        with patch.object(update, '_fetch', return_value=json.dumps(metadata()).encode()):
            release = update.latest()
            self.assertEqual(release.url, f'{update.RELEASES}/download/v99.1.0/{update.ASSET}')
            self.assertTrue(release.newer())
        for v in ('0.0.0', VERSION):
            with patch.object(update, '_fetch', return_value=json.dumps(metadata(v)).encode()):
                self.assertFalse(update.latest().newer())
                with self.assertRaises(ValueError):
                    update.download(update.latest())

    def test_reject_unstable_malformed_or_unverified_metadata(self):
        for changes in [{'prerelease': True}, {'draft': True}, {'tag_name': 'v1.0.0-rc1'},
                        {'tag_name': 'v1.0.0/../other'}, {'assets': []},
                        {'assets': [dict(metadata()['assets'][0], name='Miraa-Assistant-win-x64.zip')]},
                        {'assets': [dict(metadata()['assets'][0], digest=None)]},
                        {'assets': [dict(metadata()['assets'][0], size=update.MAX_ZIP + 1)]}]:
            with self.subTest(changes=changes), patch.object(
                    update, '_fetch', return_value=json.dumps({**metadata(), **changes}).encode()):
                with self.assertRaises(ValueError):
                    update.latest()

    def test_update_download_selects_program_zip_in_either_asset_order(self):
        path = build('v' + VERSION, self.root)
        self.assertEqual(path.name, 'Miraa-Assistant-update-win-x64.zip')
        data = path.read_bytes()
        program = dict(metadata()['assets'][0], size=len(data), digest='sha256:' + hashlib.sha256(data).hexdigest())
        portable = dict(program, name='Miraa-Assistant-win-x64.zip', size=update.MAX_ZIP + 1)
        self.enterContext(patch.object(update, 'VERSION', '0.0.0'))
        for assets in ([portable, program], [program, portable]):
            info = dict(metadata(VERSION), assets=assets)
            with self.subTest(first=assets[0]['name']), patch.object(
                    update, '_fetch', side_effect=[json.dumps(info).encode(), data]) as fetch:
                files = update.download(update.latest())
                self.assertEqual(set(files), set(update.PROGRAM_FILES))
                fetch.assert_called_with(f'{update.RELEASES}/download/v{VERSION}/{path.name}', len(data))

    def test_build_includes_program_only_and_checks_tag(self):
        out = self.root / 'dist'
        with self.assertRaises(ValueError):
            build('v1.2.3-wrong', out)
        path = build('v' + VERSION, out)
        data = path.read_bytes()
        release = release_for(data)
        files = update.unpack(data, release)
        self.assertEqual(set(files), set(update.PROGRAM_FILES))
        self.assertTrue(files['启动Miraa助手.bat'].startswith(b'@echo off\r\n'))
        self.assertTrue(files['bootstrap_runtime.ps1'].startswith(b'\xef\xbb\xbf'))
        self.assertEqual((out / (update.ASSET + '.sha256')).read_text().split(),
                         [release.digest, update.ASSET])
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            update.unpack(data[:-1] + bytes([data[-1] ^ 1]), release)
        with self.assertRaisesRegex(ValueError, '版本不匹配'):
            update.unpack(data, release_for(data, '99.1.0'))

    def test_download_refuses_unexpected_host_plain_http_and_oversize(self):
        for url, content in [('https://example.invalid/test', b'zip'), ('http://github.com/test', b'zip'),
                             ('https://release-assets.githubusercontent.com/test', b'excess')]:
            response = io.BytesIO(content)
            response.status = 200
            response.url = url
            with self.subTest(url=url), patch('urllib.request.urlopen', return_value=response):
                with self.assertRaises(ValueError):
                    update._fetch('https://github.com/test', 3)

    def test_archive_cannot_replace_user_data_or_escape_root(self):
        for path in ('settings.json', 'advanced_queue.json', 'output/x.py', 'models/file.bin',
                     'runtime/python.exe', 'runtime/Lib/site-packages/pip/__init__.py', 'runtime-bundled/python.exe',
                     '../escape.py', 'web/../settings.json', 'web/a.js:stream', 'engine/../../a.py',
                     'web\\index.html', '/web/index.html', 'web/FILE.JS', 'web/con.html', 'nul.py'):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w') as package:
                # On Windows ZipInfo normalizes backslashes in its constructor.
                # Supply the actual raw member name after construction on every OS.
                entry = zipfile.ZipInfo()
                entry.filename = update.PREFIX + path
                package.writestr(entry, 'bad')
            data = buf.getvalue()
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, '不允许'):
                update.unpack(data, release_for(data))

    def test_rollback_restores_subfolders_and_new_files_without_touching_data(self):
        original = {'web/index.html': b'old', 'engine/__init__.py': b'previous',
                    'settings.json': b'{}', 'advanced_queue.json': b'[]',
                    'models/medium.bin': b'weights', 'output/字幕.srt': b'work',
                    'cache/audio/input.wav': b'cached', 'bin/ffmpeg.exe': b'ff',
                    'runtime/python.exe': b'py', 'runtime/python311._pth': b'custom paths',
                    'runtime/Lib/site-packages/pip/__init__.py': b'local pip',
                    'runtime/Lib/site-packages/custom.py': b'user package'}
        for name, data in original.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        data = build('v' + VERSION, self.root / 'dist').read_bytes()
        files = update.unpack(data, release_for(data))
        self.enterContext(patch.object(update, 'VERSION', '0.0.0'))

        def restart(root, port, version, result):
            if result == 'updated':
                self.assertEqual((root / 'web/index.html').read_bytes(), files['web/index.html'])
                raise RuntimeError('startup failure')
            self.assertEqual(version, '0.0.0')
            for name, data in original.items():
                self.assertEqual((root / name).read_bytes(), data)
            self.assertFalse((root / 'web/review.js').exists())

        with patch.object(update, '_restart', side_effect=restart) as launch:
            update.install(self.root, 18765, VERSION, files)
        self.assertEqual([c.args[-1] for c in launch.call_args_list], ['updated', 'rollback'])
        self.assertFalse(list(self.root.rglob('.rollback-*')))
        with patch.object(update, '_restart') as launch:
            update.install(self.root, 18765, VERSION, files)
        launch.assert_called_once_with(self.root.resolve(), 18765, VERSION, 'updated')
        for name, data in {**original, **files}.items():
            self.assertEqual((self.root / name).read_bytes(), data)

    def test_packaged_server_restarts_and_answers_on_requested_port(self):
        path = build('v' + VERSION, self.root)
        with zipfile.ZipFile(path) as archive:
            archive.extractall(self.root)
        app = self.root / update.PREFIX
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        child = update._restart(app, port, VERSION, 'updated')
        try:
            self.assertIsNone(child.poll())
            self.assertEqual((app / 'logs/webui_url.txt').read_text(), f'http://127.0.0.1:{port}')
        finally:
            child.terminate()
            child.wait(timeout=10)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for module in (webui, runtime_config, workflow):
            self.enterContext(patch.object(module, 'BASE', self.root))
        self.enterContext(patch.object(webui, 'sync_active_ffmpeg'))
        self.enterContext(patch.object(webui, 'network_addresses', return_value=[]))
        self.enterContext(patch.object(webui.WebController, 'refresh_init_status'))
        self.shutdown = threading.Event()
        self.latest = self.enterContext(patch.object(update, 'latest', return_value=update.Release('99.1.0', 100, 'a'*64)))
        self.controller = webui.WebController(on_shutdown=self.shutdown.set)

    def wait_for(self, phase):
        deadline = time.monotonic() + 3
        while self.controller.get_state()['update']['phase'] != phase:
            if time.monotonic() >= deadline:
                self.fail(self.controller.get_state()['update'])
            time.sleep(.01)

    def test_opt_in_persists_only_checks_once_and_offline_does_not_block(self):
        self.latest.assert_not_called()
        self.controller.handle_api('POST', '/api/update/preference', {}, {'enabled': True})
        self.assertTrue(runtime_config.load_settings()['check_updates'])
        with patch.object(update, 'download') as download:
            self.controller = webui.WebController(on_shutdown=self.shutdown.set)
            self.wait_for('available')
            self.latest.assert_called_once()
            download.assert_not_called()
        self.latest.side_effect = OSError('offline')
        self.controller.check_updates()
        self.wait_for('error')
        self.assertIn('offline', self.controller.get_state()['update']['error'])
        self.assertIsNone(self.controller.available_release)
        self.assertFalse(self.controller.closing)

    def test_busy_or_unconfirmed_update_is_rejected(self):
        ctrl = self.controller
        ctrl.check_updates()
        self.wait_for('available')
        with self.assertRaises(ValueError):
            ctrl.install_update('99.2.0')
        for obj, field, value in [(ctrl, 'processing', True), (ctrl, 'server', Mock()),
                                  (ctrl, 'sharing_preparing', True), (ctrl, 'active_writes', 1),
                                  (ctrl, 'jobs', [{'status': '待处理'}]), (ctrl.installer, 'active', True)]:
            with self.subTest(field=field), patch.object(obj, field, value), self.assertRaises(ValueError):
                ctrl.install_update('99.1.0')
        self.assertFalse(self.shutdown.is_set())

    def test_retry_after_bad_download_and_reject_concurrent_install(self):
        ctrl = self.controller
        ctrl.check_updates()
        self.wait_for('available')
        with patch.object(update, 'download', side_effect=ValueError('invalid digest')):
            ctrl.install_update('99.1.0')
            self.wait_for('available')
        self.assertIsNone(ctrl.pending_update)
        self.assertFalse(self.shutdown.is_set())
        with patch.object(update, 'download', return_value={'test': b'new'}) as download:
            ctrl.handle_api('POST', '/api/update/install', {}, {'version': '99.1.0', 'url': 'ignored'})
            self.assertTrue(self.shutdown.wait(3))
            download.assert_called_once_with(ctrl.available_release)
            self.assertEqual(ctrl.pending_update, ('99.1.0', {'test': b'new'}))
            with self.assertRaises(ValueError):
                ctrl.install_update('99.1.0')
