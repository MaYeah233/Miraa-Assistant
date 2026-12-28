"""Compare real decoded audio, waveform clips and compatibility playback."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from engine import alignment
from engine.media import audio_cache_name, first_video, select_audio
from review import Review
from tests.test_miraa import SampleEngine
from tests.test_review import make_package, set_media
import workflow


class StreamSelectionTests(unittest.TestCase):
    def test_null_disposition_and_channels_rank_as_absent(self):
        tracks = [
            {'codec_type': 'audio', 'index': 1, 'disposition': None, 'channels': None},
            {'codec_type': 'audio', 'index': 2, 'disposition': {'default': None}, 'channels': 2},
            {'codec_type': 'audio', 'index': 3, 'channels': 2},
        ]
        self.assertEqual(select_audio({'streams': tracks}), (2, 3))
        tracks[0]['disposition'] = {'default': 1}
        self.assertEqual(select_audio({'streams': tracks}), (1, 3))

    def test_null_video_disposition_is_not_an_attached_picture(self):
        cover = {'codec_type': 'video', 'index': 0, 'disposition': {'attached_pic': 1}}
        video = {'codec_type': 'video', 'index': 1, 'disposition': None}
        self.assertIs(first_video({'streams': [cover, video]}), video)


class ReviewBoundaryTests(unittest.TestCase):
    def test_last_word_uses_same_millisecond_as_the_editor(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = make_package(root, root / 'out')
        set_media(folder, folder / 'sample.wav', duration=78399 / 16000)
        payload = Review(folder).view({})
        self.assertEqual(payload['duration_ms'], 4900)
        word = payload['lines'][-1]['words'][-1]
        self.assertEqual(word['end'], 4.9)
        word['end'] = 4.901
        with self.assertRaisesRegex(ValueError, '超出媒体时长'):
            Review(folder).save({}, payload)
        word['end'] = 4.900
        payload['lines'][-1]['chinese'] = '正在下雨'
        Review(folder).save({}, payload)
        self.assertEqual(Review(folder).view({})['lines'][-1]['chinese'], '正在下雨')


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe') and
                     importlib.util.find_spec('numpy') and importlib.util.find_spec('soundfile'),
                     '需要 FFmpeg、FFprobe、numpy 和 soundfile')
class MediaTimelineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media = self.root / 'sample.mkv'
        self.engine = alignment.Engine.__new__(alignment.Engine)
        self.engine.cache = self.root / 'cache'
        self.engine.cache.mkdir()
        self.settings = self.engine.settings = {'ffmpeg': shutil.which('ffmpeg'), 'cache': str(self.engine.cache)}
        self.engine.cancel_file = self.root / 'cancel'
        # Only word timestamps are deterministic. Decode, export and playback use real files.
        self.engine.align = SampleEngine({}, self.engine.cancel_file).align
        self.enterContext(patch.object(alignment, 'emit'))

    def video(self, *tracks, duration=6):
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        f'color=size=144x90:d={duration}', *tracks, '-c:v', 'ffv1', '-c:a',
                        'pcm_s16le', str(self.media)], check=True, timeout=15)

    def process(self):
        sub = self.root / 'both.srt'
        sub.write_text('1\n00:00:04,500 --> 00:00:05,900\n雨です\n下雨了\n', encoding='utf-8')
        job = {'video': str(self.media), 'subtitle': str(sub), 'mode': 'dialogue'}
        row, = workflow.run_jobs([job], self.settings, self.root / 'output', self.engine.cancel_file,
                                 lambda *a, **kw: None, lambda *args: self.engine)
        self.assertEqual(row['status'], 'complete', row.get('error'))
        return Review(row['directory'])

    def player_samples(self, review, start):
        import numpy as np
        webm = b''.join(review.transcode(self.settings, start))
        data = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', 'pipe:0', '-vn',
                               '-ac', '1', '-ar', '16000', '-f', 'f32le', 'pipe:1'],
                              input=webm, capture_output=True, check=True, timeout=15).stdout
        return np.frombuffer(data, '<f4')

    def test_delayed_sound_matches_media_time_after_seeking_and_export(self):
        import numpy as np
        self.video('-itsoffset', '2', '-f', 'lavfi', '-i', 'sine=frequency=330:d=4')
        review = self.process()
        self.assertEqual(review.duration, 6)
        self.assertEqual(review.segments[0]['start'], 4.6)
        self.assertIn('00:00:04,600', (review.folder / '日语.srt').read_text(encoding='utf-8'))
        for start in (0, 1.25):
            for original in (True, False):
                data = review.audio(self.settings, start, 6, original)
                samples = np.frombuffer(data, '<f4')
                self.assertAlmostEqual(len(samples) / 16000, 6 - start, delta=.001)
                self.assertAlmostEqual(np.argmax(abs(samples) > .02) / 16000, 2 - start, delta=.01)
            played = self.player_samples(review, start)
            self.assertAlmostEqual(np.argmax(abs(played) > .02) / 16000, 2 - start, delta=.02)

    def test_video_only_tail_retains_its_place_on_the_timeline(self):
        import numpy as np
        self.video('-f', 'lavfi', '-i', 'sine=frequency=330:d=6', duration=7)
        review = self.process()
        self.assertEqual(review.duration, 7)
        for original in (False, True):
            samples = np.frombuffer(review.audio(self.settings, 6.3, 7, original), '<f4')
            self.assertEqual(len(samples), 11200)
            self.assertFalse(samples.any())

    def test_legacy_vocals_are_available_only_for_a_single_unshifted_audio_track(self):
        import numpy as np
        import soundfile as sf
        folder = make_package(self.root, self.root / 'out')
        native = workflow.read_json(folder / '日语逐词.json')
        native['local_alignment']['mode'] = 'song'
        workflow.write_json(folder / '日语逐词.json', native)
        audio = folder / 'sample.wav'
        sf.write(audio, np.zeros(6 * 16000), 16000)
        dual = folder / 'dual.m4a'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=330:d=6',
                        '-f', 'lavfi', '-i', 'sine=frequency=660:d=6', '-map', '0', '-map', '1',
                        '-disposition:a:0', '0', '-disposition:a:1', 'default', '-c:a', 'aac', str(dual)],
                       check=True, timeout=15)
        for source in (audio, dual):
            set_media(folder, source, mode='song')
            cache = self.engine.cache / alignment.digest_file(source) / 'vocals_16k.wav'
            cache.parent.mkdir()
            shutil.copy2(audio, cache)
            review = Review(folder)
            self.assertEqual(review.view(self.settings)['multiple_audio'], source == dual)
            playback = Review(folder, audio_only=True)
            self.assertEqual(playback.vocals_file(self.settings), cache.resolve() if source == audio else None)
            if source == dual:
                self.assertEqual(playback.audio_stream, 1)
                samples = np.frombuffer(playback.audio(self.settings, 0, 1), '<f4')
                self.assertEqual(np.argmax(abs(np.fft.rfft(samples))), 660)

    def test_second_default_track_used_by_cache_editor_and_compatibility_player(self):
        import numpy as np
        import soundfile as sf
        self.video('-f', 'lavfi', '-i', 'sine=frequency=330:d=6', '-f', 'lavfi', '-i',
                   'sine=frequency=660:d=6', '-map', '0', '-map', '1', '-map', '2',
                   '-disposition:a:0', '0', '-disposition:a:1', 'default',
                   '-metadata:s:a:0', 'language=eng', '-metadata:s:a:1', 'language=jpn')
        cache = self.engine.cache / alignment.digest_file(self.media)
        cache.mkdir()
        for name in ('mix_16k.wav', audio_cache_name('dialogue', 1)):
            sf.write(cache / name, np.zeros(16000), 16000)
        review = self.process()
        self.assertEqual(review.info['audio_stream'], 2)
        self.assertEqual(review.local['audio_stream'], 2)
        self.assertTrue(review.view(self.settings)['multiple_audio'])
        track = alignment.AudioTrack(cache / audio_cache_name('dialogue', 2))
        for samples in (track[0:16000], self.player_samples(review, 0),
                        np.frombuffer(review.audio(self.settings, 0, 1), '<f4'),
                        np.frombuffer(review.audio(self.settings, 0, 1, original=True), '<f4')):
            self.assertEqual(np.argmax(abs(np.fft.rfft(samples[:16000]))), 660)
