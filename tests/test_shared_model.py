"""Shared PyTorch Whisper weights remain optional and can replace the CT2 model."""
import hashlib
import io
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import dependency_manager as deps


class IntelWhisperTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = {'models': str(self.root / 'models')}
        self.path = self.root / 'models' / 'whisper' / 'medium.pt'
        self.installer = deps.DependencyInstaller(lambda: self.settings)
        self.model = b'checkpoint'
        self.enterContext(patch.object(deps, 'TORCH_WHISPER_BYTES', len(self.model)))
        self.enterContext(patch.object(deps, 'TORCH_WHISPER_SHA256', hashlib.sha256(self.model).hexdigest()))

    def ready_runtime(self):
        def ready(name):
            return {'id': name, 'ok': True, 'path': name, 'can_reinstall': True}

        self.enterContext(patch.object(deps, '_check_python_components',
                                       return_value=(ready('python_transfer'), ready('python_process'))))
        for name in ('ffmpeg', 'demucs_model'):
            self.enterContext(patch.object(deps, '_check_' + name, return_value=ready(name)))

    def install_queue(self, target):
        finished = threading.Event()
        self.installer.on_complete = finished.set
        with patch.object(self.installer, '_install_one') as install:
            self.installer.start(target)
            self.assertTrue(finished.wait(3))
            self.assertFalse(self.installer.get_state()['error'])
            return [call.args[0] for call in install.call_args_list]

    def test_shared_weights_alone_satisfy_all_devices_and_bulk_install(self):
        self.ready_runtime()
        self.download(self.model)
        for device in ('cpu', 'cuda', 'xpu', 'auto'):
            with self.subTest(device=device):
                self.settings['device'] = device
                status = deps.check_all_dependencies(self.settings)
                self.assertTrue(status['torch_whisper']['ok'])
                self.assertTrue(status['summary']['all_core_ready'])
                self.assertTrue(status['summary']['ready_for_dialogue'])
                self.assertTrue(status['summary']['ready_for_song'])
                ct2 = next(c for c in status['components'] if c['id'] == 'whisper_model')
                self.assertFalse(ct2['ok'])
                self.assertTrue(ct2['can_reinstall'])
                deps.diagnose_for_action('process', self.settings)
        self.assertEqual(self.install_queue('all_missing'), [])
        self.assertEqual(self.install_queue('whisper_model'), ['whisper_model'])
        with patch.object(deps, '_check_demucs_model', return_value={
                'id': 'demucs_model', 'ok': False, 'can_reinstall': True}):
            self.assertEqual(self.install_queue('all_missing'), ['demucs_model'])

    def test_default_setup_uses_ct2_if_both_models_missing_or_shared_is_short(self):
        self.ready_runtime()
        self.assertEqual(self.install_queue('all_missing'), ['whisper_model'])
        self.assertEqual(self.install_queue('share_missing'), [])
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'short')
        self.assertEqual(self.install_queue('all_missing'), ['whisper_model'])
        with self.assertRaisesRegex(deps.DependencyError, '通用模型'):
            deps.diagnose_for_action('process', self.settings)

    def test_core_setup_and_status_do_not_require_or_hash_optional_model(self):
        self.ready_runtime()
        self.enterContext(patch.object(deps, '_check_whisper_model', return_value={'id': 'whisper_model', 'ok': True}))
        self.enterContext(patch.object(deps, '_sha256', side_effect=AssertionError('unexpected hash')))
        status = deps.check_all_dependencies(self.settings)
        self.assertFalse(status['torch_whisper']['ok'])
        self.assertTrue(status['summary']['all_core_ready'])
        self.assertNotIn('torch_whisper', [c['id'] for c in status['components']])
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'short')
        self.assertFalse(deps.check_all_dependencies(self.settings)['torch_whisper']['ok'])
        self.path.write_bytes(self.model)
        self.assertTrue(deps.check_all_dependencies(self.settings)['torch_whisper']['ok'])

    def test_local_import_rejects_wrong_checkpoint_and_preserves_old_model(self):
        source = self.root / 'medium.pt'
        source.write_bytes(self.model)
        result = deps.import_local_model('torch_whisper', source, self.settings)
        self.assertEqual(result['path'], str(self.path))
        for data in (b'short', b'x' * len(self.model)):
            source.write_bytes(data)
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, 'medium.pt'):
                deps.import_local_model('torch_whisper', source, self.settings)
            self.assertEqual(self.path.read_bytes(), self.model)

    def download(self, data):
        response = io.BytesIO(data)
        response.headers = {'Content-Length': str(len(data))}
        with patch('urllib.request.urlopen', return_value=response) as get:
            self.installer._install_one('torch_whisper', {}, self.settings, force=True)
        self.assertEqual(get.call_args.args[0].full_url, deps.TORCH_WHISPER_URL)

    def test_download_verifies_hash_before_publish_and_skips_valid_checkpoint(self):
        self.download(self.model)
        with patch('urllib.request.urlopen', side_effect=AssertionError('unexpected download')):
            self.installer._install_one('torch_whisper', {}, self.settings)
        with self.assertRaisesRegex(RuntimeError, 'SHA256'):
            self.download(b'?' * len(self.model))
        self.assertEqual(self.path.read_bytes(), self.model)
        self.assertFalse(self.path.with_suffix('.pt.part').exists())

    def test_cancelling_checksum_does_not_publish_download(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_bytes(b'previous')
        original = deps._sha256

        def cancel(path, event):
            event.set()
            return original(path, event)

        with patch.object(deps, '_sha256', side_effect=cancel), self.assertRaisesRegex(RuntimeError, '取消'):
            self.download(self.model)
        self.assertEqual(self.path.read_bytes(), b'previous')
