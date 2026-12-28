from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import drop_protocol
import library
from review import Review
import subtitle_sync
from tests.test_miraa import SampleEngine
import workflow


def set_media(folder, media, **fields):
    """Replace the sample media and its two recorded digests as a fresh export would."""
    digest = hashlib.sha256(media.read_bytes()).hexdigest()
    manifest = workflow.read_json(folder / 'material.json')
    manifest.update(video=media.name, video_sha256=digest, **fields)
    workflow.write_json(folder / 'material.json', manifest)
    path = folder / manifest['japanese']
    native = workflow.read_json(path)
    native['local_alignment']['audio_sha256'] = digest
    workflow.write_json(path, native)


def make_package(root, output, chinese=True):
    source = root / 'sample.wav'
    source.write_bytes(b'placeholder')
    job = {'video': str(source), 'mode': 'dialogue', 'layout': 'separate'}
    for key, words in [('japanese', ['水です', '雨です']), ('chinese', ['是水', '下雨了'])]:
        if key == 'chinese' and not chinese:
            continue
        sub = root / (key + '.srt')
        sub.write_text(f'1\n00:00:01,000 --> 00:00:03,000\n{words[0]}\n\n'
                       f'2\n00:00:04,000 --> 00:00:05,000\n{words[1]}\n', encoding='utf-8')
        job[key] = str(sub)
    result, = workflow.run_jobs([job], {}, output, root / 'cancel', lambda *a, **kw: None, SampleEngine)
    folder = Path(result['directory'])
    for name in ('material.json', '日语逐词.json'):
        data = workflow.read_json(folder / name)
        data.get('local_alignment', data)['review_flags'] = [{'line': 2, 'reason': '建议试听'}]
        workflow.write_json(folder / name, data)
    return folder


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = {'cache': str(self.root / 'cache')}
        self.folder = make_package(self.root, self.root / 'out')
        self.payload = Review(self.folder).view(self.settings)

    def test_skip_review_then_edit_and_reopen(self):
        items, errors = library.scan_library(self.folder)
        self.assertFalse(errors)
        self.assertTrue(items[0]['ready'])
        self.assertEqual(items[0]['pending_review'], 1)
        self.assertFalse((self.folder / '试听微调.html').exists())
        original = (self.folder / '日语逐词.json').read_bytes()
        self.payload['lines'][0]['words'][0].update(word='お水です', start=1.25, end=2.75)
        self.payload['lines'][0]['chinese'] = '这是水'
        self.payload['reviewed'] = [2]
        saved = Review(self.folder).save(self.settings, self.payload)
        self.assertNotEqual(saved['revision'], self.payload['revision'])
        doc = workflow.read_json(self.folder / '日语逐词.json')
        drop_protocol.validate_native(doc)
        self.assertFalse(doc['local_alignment']['source_text_preserved'])
        self.assertEqual(doc['output']['segments'][0]['seek'], 125)
        for name, text in [('日语.srt', 'お水です'), ('中文.srt', '这是水')]:
            cues = subtitle_sync.parse_srt((self.folder / name).read_text(encoding='utf-8'))
            self.assertEqual(cues[0], {'start': 1250, 'end': 2750, 'text': text})
        self.assertIn('水です', (self.folder / '日语_原始.srt').read_text(encoding='utf-8'))
        reopened = Review(self.folder).view(self.settings)
        self.assertEqual(reopened['reviewed'], [2])
        self.assertEqual(library.scan_library(self.folder)[0][0]['pending_review'], 0)
        reopened['lines'][0]['words'][0]['start'] = 1.5
        Review(self.folder).save(self.settings, reopened)
        self.assertEqual((self.folder / '日语逐词.json.bak').read_bytes(), original)

    def test_invalid_track_count_falls_back_to_probe_without_switching_tracks(self):
        probe = {'streams': [
            {'codec_type': 'audio', 'index': 0},
            {'codec_type': 'audio', 'index': 1, 'disposition': {'default': 1}},
        ]}
        for value in (None, '2', True, False, 0, -1, 2.5):
            with self.subTest(count=value):
                set_media(self.folder, self.folder / 'sample.wav', audio_stream=0, audio_stream_count=value)
                review = Review(self.folder)
                self.assertFalse(review.view(self.settings)['multiple_audio'])
                with patch('review._legacy_probe', return_value=probe):
                    self.assertTrue(review.view(dict(self.settings, ffmpeg='ffmpeg'))['multiple_audio'])
                self.assertEqual(review.audio_stream, 0)

    def test_conflicting_edits_are_rejected(self):
        path = self.folder / '中文.srt'
        path.write_text(path.read_text(encoding='utf-8').replace('是水', '外部修改'), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '其他操作'):
            Review(self.folder).save(self.settings, self.payload)
        self.assertIn('外部修改', path.read_text(encoding='utf-8'))

    def test_invalid_times_and_missing_words_leave_files_unchanged(self):
        original = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        for values in [{'start': -1}, {'start': True}, {'end': 4.2}, {'end': float('nan')},
                       {'end': 1.1001}, {'word': ''}]:
            payload = deepcopy(self.payload)
            payload['lines'][0]['words'][0].update(values)
            with self.subTest(values=values), self.assertRaises(ValueError):
                Review(self.folder).save(self.settings, payload)
        self.payload['lines'][1]['words'][0]['end'] = 7
        with self.assertRaisesRegex(ValueError, '时长'):
            Review(self.folder).save(self.settings, self.payload)
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, original)

    def test_japanese_only(self):
        folder = make_package(self.root, self.root / 'out', chinese=False)
        payload = Review(folder).view(self.settings)
        self.assertIsNone(payload['lines'][0]['chinese'])
        payload['lines'][0]['words'][0]['start'] = 1.7
        Review(folder).save(self.settings, payload)
        self.assertFalse((folder / '中文.srt').exists())
        self.assertTrue(Review(folder).local['source_text_preserved'])
