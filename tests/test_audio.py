"""Streaming boundary tests. No models, GPU or actual media are required."""
import importlib.util
import io
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

from engine import alignment


@unittest.skipUnless(importlib.util.find_spec('numpy') and importlib.util.find_spec('soundfile'),
                     '音频测试需 numpy 和 soundfile')
class StreamingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.engine = alignment.Engine.__new__(alignment.Engine)
        self.engine.settings = {'ffmpeg': shutil.which('ffmpeg')}
        self.engine.cache = self.root
        self.engine.cancel_file = self.root / 'cancel'
        self.enterContext(patch.object(alignment, 'emit'))

    def test_song_windows_keep_order_duration_and_trim_context(self):
        import numpy as np
        import soundfile as sf
        # A time ramp makes duplicated and missing frames at a seam observable.
        rate, seconds = 44100, 8
        mono = np.arange(rate * seconds + 101, dtype='float32') / rate
        stereo = np.stack((mono, mono), axis=1)
        lengths = []

        def fake_separation(window):
            lengths.append(len(window))
            size = (len(window) * 16000 + rate - 1) // rate
            return window[0, 0] + np.arange(size) / 16000

        self.engine._separate = fake_separation
        path = self.root / 'audio.wav'
        with patch.object(alignment, 'SONG_WINDOW_SECONDS', 3), \
             patch.object(alignment, 'SONG_CONTEXT_SECONDS', 1), \
             patch.dict(sys.modules, {'torch': Mock()}), \
             sf.SoundFile(path, 'w', samplerate=16000, channels=1, subtype='FLOAT') as stream:
            self.engine._decode(io.BytesIO(stereo.tobytes()), stream, True, 'test')
        self.assertEqual(lengths, [rate * 4, rate * 5, rate * 3 + 101])
        track = alignment.AudioTrack(path)
        self.assertEqual(len(track), seconds * 16000 + 37)
        np.testing.assert_allclose(track[0:len(track)], np.arange(len(track)) / 16000, atol=1e-6)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), '需要 FFmpeg 和 FFprobe')
    def test_decode_reuse_and_cancel_without_partial_cache(self):
        source = self.root / 'test.wav'
        with wave.open(str(source), 'wb') as out:
            out.setparams((1, 2, 16000, 0, 'NONE', ''))
            out.writeframes(b'\x01\x00' * 48000)
        with patch.object(alignment.subprocess, 'Popen', wraps=alignment.subprocess.Popen) as launch:
            t = self.engine.audio(source, 'dialogue', 'hash', 'job')
        command = launch.call_args.args[0]
        input_options = command[:command.index('-i')]
        self.assertEqual(input_options[input_options.index('-protocol_whitelist') + 1], 'file,pipe')
        self.assertEqual(len(t), 48000)
        self.assertEqual(len(t[14000:16400]), 2400)
        with patch('subprocess.Popen', side_effect=AssertionError('缓存命中不应重新解码')):
            self.assertEqual(len(self.engine.audio(source, 'dialogue', 'hash', 'job')), 48000)
        self.engine.cancel_file.touch()
        with self.assertRaises(alignment.Cancelled):
            self.engine.audio(source, 'dialogue', 'cancelled', 'job')
        self.assertEqual(list((self.root / 'cancelled').iterdir()), [])

    def test_alignment_reads_only_the_sentence_and_restores_absolute_time(self):
        import numpy as np

        class Track:
            def __len__(self):
                return 3600 * 16000

            def __getitem__(self, window):
                return np.zeros(window.stop - window.start, dtype='float32')

        self.engine.whisper = Mock()
        self.engine.whisper.align_words.return_value.to_dict.return_value = {
            'segments': [{'words': [{'word': '水', 'start': 0.35, 'end': 1.0}]}]}
        with patch.dict(sys.modules, {'stable_whisper': Mock()}):
            result = self.engine.align(Track(), [{'start': 3456, 'end': 3460, 'text': '水'}], 'job')
        samples, cues = self.engine.whisper.align_words.call_args.args
        self.assertEqual(len(samples), 76000)
        self.assertEqual(cues[0]['start'], 0)
        word = result[0]['words'][0]
        self.assertEqual((word['word'], word['start'], word['end']), ('水', 3456, 3456.65))

    def test_alignment_loads_only_the_local_faster_whisper_cpu_model(self):
        self.engine.models = self.root
        self.engine.whisper = None
        model = self.root / 'faster_whisper' / 'medium'
        model.mkdir(parents=True)
        (model / 'model.bin').touch()
        stable = Mock()
        with patch.dict(sys.modules, {'stable_whisper': stable}):
            self.engine.align([], [], 'job')
            self.engine.align([], [], 'job')
        stable.load_faster_whisper.assert_called_once()
        args, kwargs = stable.load_faster_whisper.call_args
        self.assertEqual(args[0], str(model))
        self.assertEqual((kwargs['device'], kwargs['compute_type']), ('cpu', 'int8'))
        self.assertTrue(kwargs['local_files_only'])
        stable.load_model.assert_not_called()
