"""No network or large model files required."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dependency_manager as deps
from file_batch import publish_files


def response(start, end, total=100):
    resp = io.BytesIO(bytes(range(start, end + 1)))
    resp.status = 206
    resp.headers = {'Content-Range': f'bytes {start}-{end}/{total}', 'Content-Length': str(end - start + 1)}
    return resp


class Downloads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.installer = deps.DependencyInstaller(lambda: {})
        self.url = 'https://example.invalid/file'
        self.dest = self.root / 'file'
        (self.root / 'file.part').write_bytes(bytes(range(60)))
        (self.root / 'file.part.meta').write_text(self.url, encoding='utf-8')

    def download(self):
        return self.installer._download_with_mirrors([('test', self.url)], self.dest, min_bytes=80)

    def test_capped_range_requires_next_request(self):
        with patch('urllib.request.urlopen', side_effect=[response(60, 89), response(90, 99)]) as get:
            self.assertEqual(self.download().read_bytes(), bytes(range(100)))
        self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list],
                         ['bytes=60-', 'bytes=90-'])
        self.assertFalse((self.root / 'file.part').exists())

    def test_unexpected_range_never_replaces_existing_file(self):
        for replies in ([response(60, 89), response(90, 99, 101)], [response(60, 99, '*')],
                        [response(61, 99)], [response(60, 100)]):
            with self.subTest(replies=replies), patch('urllib.request.urlopen', side_effect=replies):
                (self.root / 'file.part').write_bytes(bytes(range(60)))
                self.dest.write_bytes(b'previous')
                with self.assertRaises(RuntimeError):
                    self.download()
                self.assertEqual(self.dest.read_bytes(), b'previous')

    def test_range_ignored_restarts_without_appending(self):
        full = io.BytesIO(bytes(range(100)))
        full.status = 200
        full.headers = {'Content-Length': '100'}
        with patch('urllib.request.urlopen', return_value=full):
            self.assertEqual(self.download().read_bytes(), bytes(range(100)))

    def test_whisper_failure_on_last_download_keeps_whole_set(self):
        target = self.root / 'faster_whisper' / 'medium'
        target.mkdir(parents=True)
        files = [(name, 1) for name, _ in deps.WHISPER_FILES]
        for name, _ in files:
            (target / name).write_bytes(b'old')

        def save(urls, staged, **kwargs):
            staged.parent.mkdir(exist_ok=True, parents=True)
            if staged.name == 'model.bin':
                raise RuntimeError('offline')
            staged.write_bytes(b'new')

        with patch.object(deps, 'WHISPER_FILES', files), \
             patch.object(self.installer, '_download_with_mirrors', side_effect=save):
            with self.assertRaises(RuntimeError):
                self.installer._install_one('whisper_model', {'whisper': [('test', self.url)]},
                                            {'models': self.root}, force=True)
        for name, _ in files:
            self.assertEqual((target / name).read_bytes(), b'old')

    def test_bad_demucs_digest_preserves_previous_weights(self):
        dest = self.root / 'torch' / 'hub' / 'checkpoints' / deps.DEMUCS_FILENAME
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b'old')
        with patch.object(self.installer, '_download_with_mirrors',
                          side_effect=lambda urls, target, **kw: target.write_bytes(b'bad')):
            with self.assertRaisesRegex(RuntimeError, 'SHA256'):
                self.installer._install_one('demucs_model', {'demucs': []}, {'models': self.root}, force=True)
        self.assertEqual(dest.read_bytes(), b'old')

    def test_mid_publish_failure_rolls_back_replaced_and_new_files(self):
        a, b, c = (self.root / name for name in 'abc')
        a.write_bytes(b'old')
        staged = self.root / 'stage'
        staged.mkdir()
        (staged / 'a').write_bytes(b'new')
        (staged / 'b').write_bytes(b'new')
        with self.assertRaises(FileNotFoundError):
            publish_files({staged / 'a': a, staged / 'b': b, staged / 'c': c})
        self.assertEqual(a.read_bytes(), b'old')
        self.assertFalse(b.exists())
