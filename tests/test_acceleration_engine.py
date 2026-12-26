"""Exercise the worker's device routing without a GPU, network or model weights."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

import dependency_manager as deps
from engine import alignment


def aligned(text):
    result = Mock()
    result.to_dict.return_value = {'segments': [{'words': [
        {'word': text, 'start': .35, 'end': 1, 'probability': .8}]}]}
    return result


CUES = [dict(start=i, end=i + 1, text=str(i)) for i in (1, 3, 5)]
AUDIO = range(8 * 16000)


class AccelerationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = {'cache': str(self.root / 'cache'), 'models': str(self.root / 'models'),
                         'device': 'cuda', 'ffmpeg': 'ffmpeg'}
        self.devices = Mock()
        self.devices.select_device.side_effect = lambda settings, stage: (settings['device'], 'test')
        self.devices.alignment_backend.return_value = 'faster'
        self.stable = Mock()
        self.torch = MagicMock()
        whisper = Mock()
        whisper._ALIGNMENT_HEADS = {'medium': b'heads'}
        self.enterContext(patch.dict(sys.modules, {
            'engine.devices': self.devices, 'stable_whisper': self.stable,
            'whisper': whisper, 'torch': self.torch,
        }))
        self.events = self.enterContext(patch.object(alignment, 'emit'))
        self.enterContext(patch.dict('os.environ'))
        self.engine = alignment.Engine(self.settings, self.root / 'cancel')

    def install_faster(self):
        local = self.engine.models / 'faster_whisper' / 'medium'
        local.mkdir(parents=True)
        (local / 'model.bin').touch()

    def install_torch(self):
        self.devices.alignment_backend.return_value = 'torch'
        checkpoint = deps.torch_whisper_path(self.settings)
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_bytes(b'medium')
        self.enterContext(patch.object(deps, 'TORCH_WHISPER_SHA256', hashlib.sha256(b'medium').hexdigest()))
        model = MagicMock()
        model.eval.return_value = model
        model.alignment_heads.indices.return_value[0].unique.return_value.tolist.return_value = [2]
        model.align_words.return_value = aligned('1')
        self.stable.load_model.return_value = model
        return model

    def test_cuda_mid_cue_failure_keeps_completed_cues_and_disables_gpu_for_batch(self):
        self.install_faster()
        gpu, cpu = Mock(), Mock()
        gpu.align_words.side_effect = [aligned('1'), RuntimeError('out of memory')]
        cpu.align_words.side_effect = [aligned('3'), aligned('5'), aligned('1')]
        self.stable.load_faster_whisper.side_effect = [gpu, cpu]
        result = self.engine.align(AUDIO, CUES, 'one')
        self.assertEqual([r['words'][0]['word'] for r in result], ['1', '3', '5'])
        self.assertEqual([r['words'][0]['start'] for r in result], [1, 3, 5])
        self.assertEqual(gpu.align_words.call_args.args, cpu.align_words.call_args_list[0].args)
        self.assertEqual(self.engine.device_report['alignment'], 'cuda+cpu')
        self.assertIn('out of memory', self.engine.device_report['fallbacks'][0])
        self.engine.align(AUDIO, CUES[:1], 'two')
        self.assertEqual(self.engine.device_report['alignment'], 'cpu')
        self.assertEqual(self.engine.device_report['backend'], 'faster')
        self.devices.select_device.assert_called_once()
        calls = self.stable.load_faster_whisper.call_args_list
        self.assertEqual([(c.kwargs['device'], c.kwargs['compute_type']) for c in calls],
                         [('cuda', 'float16'), ('cpu', 'int8')])
        self.assertTrue(all(c.kwargs['local_files_only'] for c in calls))

    def test_xpu_moves_dense_whisper_modules_and_leaves_sparse_heads_on_cpu(self):
        self.settings['device'] = 'xpu'
        model = self.install_torch()
        self.engine.align(AUDIO, CUES[:1], 'one')
        self.stable.load_model.assert_called_once_with(str(deps.torch_whisper_path(self.settings)), device='cpu')
        self.stable.load_faster_whisper.assert_not_called()
        model.to.assert_not_called()
        model.encoder.to.assert_called_once_with('xpu')
        model.decoder.to.assert_called_once_with('xpu')
        model.set_alignment_heads.assert_called_once_with(b'heads')
        hook = model.decoder.blocks[2].cross_attn.register_forward_hook.call_args.args[0]
        scores = Mock()
        self.assertEqual(hook(None, None, ('values', scores)), ('values', scores.cpu.return_value))
        self.assertEqual(self.engine.device_report['alignment'], 'xpu')
        self.assertEqual(self.engine.device_report['backend'], 'torch')

    def test_cuda_torch_failure_retries_same_checkpoint_without_ct2(self):
        model = self.install_torch()
        self.stable.load_model.side_effect = [RuntimeError('device missing'), model]
        self.engine.align(AUDIO, CUES[:1], 'one')
        calls = self.stable.load_model.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(self.engine.device_report['alignment'], 'cpu')
        self.assertEqual(self.engine.device_report['backend'], 'torch')
        self.stable.load_faster_whisper.assert_not_called()

    def test_tampered_torch_checkpoint_is_never_loaded(self):
        self.install_torch()
        deps.torch_whisper_path(self.settings).write_bytes(b'unsafe')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.engine.align(AUDIO, CUES[:1], 'one')
        self.stable.load_model.assert_not_called()

    def test_cancellation_never_retries(self):
        self.install_faster()
        self.stable.load_faster_whisper.side_effect = alignment.Cancelled()
        with self.assertRaises(alignment.Cancelled):
            self.engine.align(AUDIO, CUES[:1], 'one')
        self.stable.load_faster_whisper.assert_called_once()
        self.assertEqual(self.engine.device_report['fallbacks'], [])

    def test_xpu_demucs_retries_same_window_without_changing_alignment_device(self):
        self.settings['device'] = 'xpu'
        self.engine._start_stage('separation', 'one')
        mix = self.torch.from_numpy.return_value.T
        ref = mix.mean.return_value
        ref.__len__.return_value = 10
        ref.std.return_value = 1
        mix.shape = (2, 10)
        source = MagicMock()
        source.cpu.return_value.shape = mix.shape
        pretrained, apply, functional = MagicMock(), MagicMock(), MagicMock()
        pretrained.get_model.return_value.to.return_value.eval.return_value.sources = ['vocals']
        apply.apply_model.side_effect = [RuntimeError('unsupported op'), [[source]]]
        window = Mock()
        with patch.dict(sys.modules, {'demucs.apply': apply, 'demucs.pretrained': pretrained,
                                      'torchaudio.functional': functional}):
            self.engine._infer('separation', self.engine._separate, window)
        self.assertEqual([c.kwargs['device'] for c in apply.apply_model.call_args_list], ['xpu', 'cpu'])
        self.assertEqual(window.copy.call_count, 2)
        self.assertEqual(self.engine.device_report['separation'], 'cpu')
        self.install_torch()
        self.engine.align(AUDIO, CUES[:1], 'one')
        self.assertEqual(self.engine.device_report['alignment'], 'xpu')

    def test_refresh_only_bypasses_vocals_and_failed_refresh_preserves_cache(self):
        folder = self.engine.cache / 'hash'
        folder.mkdir()
        vocals = folder / 'vocals_16k.wav'
        vocals.write_bytes(b'cached')
        (folder / 'mix_16k.wav').write_bytes(b'cached')
        with patch.dict(sys.modules, {'soundfile': Mock()}), patch.object(alignment, 'AudioTrack'), \
             patch('subprocess.Popen', side_effect=OSError('decoder failed')) as decoder:
            self.engine.audio('test', 'song', 'hash', 'one')
            self.assertEqual(self.engine.device_report['separation'], 'cached')
            self.settings['refresh_vocals'] = True
            self.engine.audio('test', 'dialogue', 'hash', 'two')
            self.assertEqual(self.engine.device_report['separation'], 'skipped')
            decoder.assert_not_called()
            with self.assertRaisesRegex(OSError, 'decoder failed'):
                self.engine.audio('test', 'song', 'hash', 'three')
            self.assertEqual(vocals.read_bytes(), b'cached')
