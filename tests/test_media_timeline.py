"""Compare real decoded audio, waveform clips and compatibility playback."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from engine import alignment
from engine.media import AUDIO_TIMELINE, audio_cache_name, first_video, select_audio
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

    def run_job(self):
        sub = self.root / 'both.srt'
        sub.write_text('1\n00:00:04,500 --> 00:00:05,900\n雨です\n下雨了\n', encoding='utf-8')
        job = {'video': str(self.media), 'subtitle': str(sub), 'mode': 'dialogue'}
        row, = workflow.run_jobs([job], self.settings, self.root / 'output', self.engine.cancel_file,
                                 lambda *a, **kw: None, lambda *args: self.engine)
        return row

    def process(self):
        row = self.run_job()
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

    def test_common_timestamp_origin_does_not_add_a_silent_tail(self):
        import numpy as np
        for extension, video, audio, delay in (('mkv', 'ffv1', 'pcm_s16le', 0),
                                                ('mkv', 'ffv1', 'pcm_s16le', 2),
                                                ('webm', 'libvpx', 'libopus', 0),
                                                ('mp4', 'mpeg4', 'aac', 0)):
            with self.subTest(extension=extension, delay=delay):
                self.media = self.root / f'offset-{delay}.{extension}'
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=6',
                                '-itsoffset', str(delay), '-f', 'lavfi', '-i', f'sine=frequency=330:d={6-delay}',
                                '-output_ts_offset', '2', '-c:v', video, '-c:a', audio, str(self.media)],
                               check=True, timeout=15)
                review = self.process()
                self.assertEqual(review.info['audio_timeline'], AUDIO_TIMELINE)
                self.assertAlmostEqual(review.duration, 6, delta=.04)
                cache = alignment.AudioTrack(review._audio_file(self.settings, False))
                self.assertAlmostEqual(len(cache) / 16000, 6, delta=.04)
                played = self.player_samples(review, 0)
                self.assertAlmostEqual(len(played) / 16000, 6, delta=.06)
                for samples in (cache[0:len(cache)], played):
                    self.assertAlmostEqual(np.argmax(abs(samples) > .02) / 16000, delay, delta=.04)

                if extension == 'mkv' and not delay:
                    # Previous results recorded 8 s with an explicit audio stream.
                    legacy = dict(review.info, duration=8)
                    del legacy['audio_timeline']
                    workflow.write_json(review.folder / 'material.json', legacy)
                    cache.path.rename(cache.path.with_name('mix_16k_v2_1.wav'))
                    reopened = Review(review.folder)
                    self.assertEqual(reopened.view(self.settings)['duration'], 6)
                    self.assertEqual(reopened._audio_file(self.settings, False), reopened.video)

    def test_short_packet_gaps_and_small_timestamp_jitter(self):
        import numpy as np
        for extension, codec, audio, filters in (
                ('mkv', 'ffv1', 'pcm_s16le', "aselect='not(between(t,1,1.065))'"),
                ('mp4', 'mpeg4', 'aac', "aselect='not(between(t,1,1.065)+between(t,2,2.045))'"),
                ('mkv', 'ffv1', 'pcm_s16le', "asetpts='PTS+0.002*sin(N)/TB'")):
            with self.subTest(extension=extension, filters=filters):
                self.media = self.root / f'{filters[:7]}.{extension}'
                subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=6',
                                '-f', 'lavfi', '-i', "aevalsrc='sin(2*PI*440*t)*between(t,3,4)':s=48000:d=6",
                                '-af', 'asetnsamples=n=960,' + filters, '-g', '12', '-c:v', codec, '-c:a', audio,
                                str(self.media)], check=True, timeout=15)
                review = self.process()
                self.assertAlmostEqual(review.duration, 6, delta=.01)
                for original in (False, True):
                    samples = np.frombuffer(review.audio(self.settings, 2.5, 5.5, original), '<f4')
                    self.assertEqual(len(samples), 3 * 16000)
                    self.assertAlmostEqual(2.5 + np.argmax(abs(samples) > .1) / 16000, 3, delta=.005)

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
        for name in ('mix_16k.wav', 'mix_16k_v2_2.wav', audio_cache_name('dialogue', 1)):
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

    def test_changed_source_does_not_publish_bad_audio_for_retry(self):
        import numpy as np
        import soundfile as sf
        self.media = self.root / 'source.wav'
        original = self.root / '440.wav'
        changed = self.root / '880.wav'
        for path, hz in ((original, 440), (changed, 880)):
            sf.write(path, np.sin(2*np.pi*hz*np.arange(6*16000)/16000), 16000)
        digest = alignment.digest_file
        track_type = alignment.AudioTrack
        cache = self.engine.cache / digest(original)
        replacement = self.root / 'swap.wav'

        def replace_after_hash(path):
            result = digest(path)
            replacement.replace(path)
            return result

        def replace_before_publish(path, *args):
            track = track_type(path, *args)
            replacement.replace(self.media)
            return track

        for phase in ('after_hash', 'before_publish'):
            with self.subTest(phase=phase):
                shutil.copy2(original, self.media)
                shutil.copy2(changed, replacement)
                hook = (patch.object(alignment, 'digest_file', replace_after_hash) if phase == 'after_hash'
                        else patch.object(alignment, 'AudioTrack', replace_before_publish))
                with hook:
                    row = self.run_job()
                self.assertEqual(row['status'], 'failed')
                self.assertIn('音视频发生变化', row['error'])
                self.assertEqual(list(cache.glob('*.wav')), [])
        shutil.copy2(original, self.media)
        review = self.process()
        for original_only in (False, True):
            data = review.audio(self.settings, 0, 1, original_only)
            self.assertEqual(np.argmax(abs(np.fft.rfft(np.frombuffer(data, '<f4')))), 440)
