"""No network or large model files required."""
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dependency_manager as deps
from file_batch import RollbackError, publish_files


def full_response(data, declared=None):
    resp = io.BytesIO(data)
    resp.status = 200
    resp.headers = {'Content-Length': str(len(data) if declared is None else declared)}
    return resp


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
        self.urls = [('first', 'https://other.invalid/file'), ('second', self.url)]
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
        with patch('urllib.request.urlopen', return_value=full_response(bytes(range(100)))):
            self.assertEqual(self.download().read_bytes(), bytes(range(100)))

    def test_existing_partial_prioritizes_second_mirror(self):
        with patch('urllib.request.urlopen', return_value=response(60, 99)) as get:
            self.installer._download_with_mirrors(self.urls, self.dest, min_bytes=80)
        get.assert_called_once()
        request = get.call_args.args[0]
        self.assertEqual((request.full_url, request.get_header('Range')), (self.url, 'bytes=60-'))
        self.assertEqual(self.dest.read_bytes(), bytes(range(100)))
        self.assertFalse((self.root / 'file.part.meta').exists())

    def test_offline_mirrors_preserve_existing_partial(self):
        with patch('urllib.request.urlopen', side_effect=OSError('offline')) as get:
            with self.assertRaisesRegex(RuntimeError, 'offline'):
                self.installer._download_with_mirrors(self.urls, self.dest)
        self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list],
                         ['bytes=60-', None])
        self.assertEqual((self.root / 'file.part').read_bytes(), bytes(range(60)))
        self.assertEqual((self.root / 'file.part.meta').read_text(encoding='utf-8'), self.url)

    def test_interrupted_mirrors_resume_independently_and_clean_up_on_success(self):
        dest = self.root / 'model.bin'
        replies = [full_response(b'x' * 20, 100), full_response(bytes(range(40)), 100)]
        with patch('urllib.request.urlopen', side_effect=replies) as get:
            with self.assertRaises(RuntimeError):
                self.installer._download_with_mirrors(self.urls, dest)
        self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list], [None, None])
        with patch('urllib.request.urlopen', side_effect=[OSError('offline'), response(40, 99)]) as get:
            self.installer._download_with_mirrors(self.urls, dest)
        self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list],
                         ['bytes=20-', 'bytes=40-'])
        self.assertEqual(dest.read_bytes(), bytes(range(100)))
        self.assertFalse(list(self.root.glob('model.bin.*.part')))

    def test_profile_change_keeps_unrelated_files_and_reclaims_stale_part(self):
        dest = self.root / 'model.bin'
        unrelated = self.root / 'model.bin.other.part'
        unrelated.write_bytes(b'keep')
        with patch('urllib.request.urlopen', return_value=full_response(b'partial', 100)):
            with self.assertRaises(RuntimeError):
                self.installer._download_with_mirrors(self.urls[:1], dest)
        self.assertEqual(len(list(self.root.glob('model.bin.*.part'))), 2)
        with patch('urllib.request.urlopen', return_value=full_response(bytes(range(100)))) as get:
            self.installer._download_with_mirrors(self.urls[1:], dest)
        self.assertIsNone(get.call_args.args[0].get_header('Range'))
        self.assertEqual(list(self.root.glob('model.bin.*.part')), [unrelated])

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


class DemucsWeights(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = {'models': self.root}
        self.dest = self.root / 'torch' / 'hub' / 'checkpoints' / deps.DEMUCS_FILENAME
        self.dest.parent.mkdir(parents=True)
        self.installer = deps.DependencyInstaller(lambda: self.settings)
        self.profile = {'demucs': [('first', 'https://example.invalid/one'), ('second', 'https://example.invalid/two')]}
        self.good = bytes(range(100))
        self.bad = bytes(100)
        self.enterContext(patch.object(deps, 'DEMUCS_MIN_BYTES', 80))
        self.enterContext(patch.object(deps, 'DEMUCS_SHA_PREFIX', hashlib.sha256(self.good).hexdigest()[:8]))

    def test_bad_local_import_preserves_previous_weights(self):
        self.dest.write_bytes(self.good)
        source = self.root / 'weights.th'
        source.write_bytes(self.bad)
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            deps.import_local_model('demucs_model', source, self.settings)
        self.assertEqual(self.dest.read_bytes(), self.good)
        self.assertEqual(source.read_bytes(), self.bad)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_valid_import_and_cached_checks_with_forced_recheck(self):
        source = self.root / 'weights.th'
        source.write_bytes(self.good)
        self.assertTrue(deps.import_local_model('demucs_model', source, self.settings)['ok'])
        with patch.object(deps, '_sha256', wraps=deps._sha256) as digest:
            for _ in range(2):
                self.assertTrue(deps._check_demucs_model(self.settings)['ok'])
            self.assertEqual(digest.call_count, 1)
            self.assertTrue(deps._check_demucs_model(self.settings, force_probe=True)['ok'])
            self.assertEqual(digest.call_count, 2)
        replacement = self.root / 'other.th'
        replacement.write_bytes(self.bad)
        replacement.replace(self.dest)
        self.assertFalse(deps._check_demucs_model(self.settings)['ok'])

    def test_repair_corrupt_weights_tries_second_mirror_after_digest_failure(self):
        self.dest.write_bytes(self.bad)
        self.assertFalse(deps._check_demucs_model(self.settings)['ok'])
        with patch('urllib.request.urlopen', side_effect=[full_response(self.bad), full_response(self.good)]) as get:
            self.installer._install_one('demucs_model', self.profile, self.settings)
        self.assertEqual([call.args[0].full_url for call in get.call_args_list],
                         [url for _, url in self.profile['demucs']])
        self.assertEqual(self.dest.read_bytes(), self.good)
        self.assertTrue(deps._check_demucs_model(self.settings)['ok'])
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_bad_demucs_digest_preserves_previous_weights(self):
        self.dest.write_bytes(self.good)
        with patch('urllib.request.urlopen', side_effect=[full_response(self.bad), full_response(self.bad)]):
            with self.assertRaisesRegex(RuntimeError, 'SHA256'):
                self.installer._install_one('demucs_model', self.profile, self.settings, force=True)
        self.assertEqual(self.dest.read_bytes(), self.good)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_cancel_during_digest_does_not_try_next_mirror(self):
        self.dest.write_bytes(b'previous')
        digest = deps._sha256

        def cancel(path, event):
            event.set()
            return digest(path, event)

        with patch('urllib.request.urlopen', return_value=full_response(self.good)) as get, \
             patch.object(deps, '_sha256', side_effect=cancel):
            with self.assertRaisesRegex(RuntimeError, '取消'):
                self.installer._install_one('demucs_model', self.profile, self.settings, force=True)
        get.assert_called_once()
        self.assertEqual(self.dest.read_bytes(), b'previous')


class FFmpegInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = Path(tmp.name) / 'stage'
        self.bin = Path(tmp.name) / 'bin'
        for folder, content in ((self.stage, b'new'), (self.bin, b'old')):
            folder.mkdir()
            for name in ('ffmpeg.exe', 'ffprobe.exe'):
                (folder / name).write_bytes(content)

    def test_success_returns_installed_pair_info(self):
        installed = {'ffmpeg': str(self.bin / 'ffmpeg.exe'), 'version': 'new'}
        with patch.object(deps, 'test_ffmpeg_pair', side_effect=[{}, installed]) as verify:
            self.assertEqual(deps._install_ffmpeg_pair(self.stage, self.bin), installed)
        self.assertEqual([call.args[0] for call in verify.call_args_list], [self.stage, self.bin])
        self.assertEqual({file.name: file.read_bytes() for file in self.bin.iterdir()},
                         {'ffmpeg.exe': b'new', 'ffprobe.exe': b'new'})

    def test_rollback_failure_keeps_backup_and_restores_other_file(self):
        replace = Path.replace
        attempted = []

        def block_first_restore(path, target):
            if path.parent.name.startswith('.rollback-'):
                attempted.append(target.name)
                if len(attempted) == 1:
                    raise PermissionError('in use')
            return replace(path, target)

        with patch.object(deps, 'test_ffmpeg_pair', side_effect=[{}, ValueError('validation failed')]), \
             patch.object(Path, 'replace', block_first_restore):
            with self.assertRaises(RollbackError) as error:
                deps._install_ffmpeg_pair(self.stage, self.bin)
        self.assertCountEqual(attempted, ['ffmpeg.exe', 'ffprobe.exe'])
        self.assertEqual((self.bin / attempted[1]).read_bytes(), b'old')
        backup, = self.bin.glob('.rollback-*')
        self.assertIn(str(backup), str(error.exception))
        self.assertIn(attempted[0], str(error.exception))
        saved, = backup.glob(f'*-{attempted[0]}')
        self.assertEqual(saved.read_bytes(), b'old')
