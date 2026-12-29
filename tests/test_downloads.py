"""No network or large model files required."""
import errno
import hashlib
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import shutil
import struct
from subprocess import TimeoutExpired
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
import zipfile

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

    def test_pinned_official_download_resumes_legacy_main_partial(self):
        dest = self.root / 'model.bin'
        url = deps.MIRROR_PROFILES['official']['whisper'][0][1] + dest.name
        old = 'https://huggingface.co/Systran/faster-whisper-medium/resolve/main/model.bin'
        self.assertNotEqual(url, old)
        (self.root / 'model.bin.part').write_bytes(bytes(range(60)))
        (self.root / 'model.bin.part.meta').write_text(old, encoding='utf-8')
        digest = hashlib.sha256(bytes(range(100))).hexdigest()
        with patch('urllib.request.urlopen', return_value=response(60, 99)) as get:
            self.installer._download_with_mirrors([('HF', url)], dest, expected_sha256=digest)
        self.assertEqual(get.call_args.args[0].get_header('Range'), 'bytes=60-')
        self.assertEqual(dest.read_bytes(), bytes(range(100)))

    def test_oversized_range_body_is_not_a_resumable_partial(self):
        bad = response(60, 99)
        bad.headers = {'Content-Range': 'bytes 60-89/100'}
        with patch('urllib.request.urlopen', return_value=bad), self.assertRaisesRegex(RuntimeError, '超过'):
            self.download()
        self.assertFalse((self.root / 'file.part').exists())
        self.assertFalse(self.dest.exists())

    def test_interrupted_mirrors_resume_independently_and_clean_up_on_success(self):
        dest = self.root / 'model.bin'
        replies = [full_response(bytes(range(20)), 100), full_response(b'x' * 40, 100)]
        with patch('urllib.request.urlopen', side_effect=replies) as get:
            with self.assertRaises(RuntimeError):
                self.installer._download_with_mirrors(self.urls, dest)
        self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list], [None, None])
        with patch('urllib.request.urlopen', side_effect=[OSError('offline'), response(20, 99)]) as get:
            self.installer._download_with_mirrors(self.urls, dest)
        self.assertEqual([call.args[0].get_header('Range') for call in get.call_args_list],
                         ['bytes=40-', 'bytes=20-'])
        self.assertEqual([call.args[0].full_url for call in get.call_args_list], [url for _, url in reversed(self.urls)])
        self.assertEqual(dest.read_bytes(), bytes(range(100)))
        self.assertFalse(list(self.root.glob('model.bin.*.part')))

    def test_failed_mirror_switches_limit_partials_and_keep_the_longest(self):
        dest = self.root / 'model.bin'
        urls = [('mirror', f'{self.url}/{i}') for i in range(4)]
        replies = [full_response(bytes(range(n)), 100) for n in (93, 95, 91, 94)]
        with patch('urllib.request.urlopen', side_effect=replies), self.assertRaises(RuntimeError):
            self.installer._download_with_mirrors(urls, dest, min_bytes=80)
        saved, = self.root.glob('model.bin.*.part')
        self.assertEqual(saved.read_bytes(), bytes(range(95)))
        with patch('urllib.request.urlopen', return_value=response(95, 99)) as get, \
             patch('shutil.disk_usage', return_value=Mock(free=5)):
            self.installer._download_with_mirrors(urls, dest, min_bytes=80)
        self.assertEqual(get.call_args.args[0].full_url, urls[1][1])
        self.assertEqual(get.call_args.args[0].get_header('Range'), 'bytes=95-')
        self.assertEqual(dest.read_bytes(), bytes(range(100)))
        self.assertFalse(saved.exists())

    def test_inactive_mirror_does_not_evict_the_only_usable_resume(self):
        # The legacy 60-byte part belongs to a mirror outside the selected profile.
        active = self.urls[:1]
        with patch('urllib.request.urlopen', return_value=full_response(bytes(range(55)), 100)), \
             self.assertRaises(RuntimeError):
            self.installer._download_with_mirrors(active, self.dest, min_bytes=80)
        with patch('urllib.request.urlopen', return_value=response(55, 99)) as get:
            self.installer._download_with_mirrors(active, self.dest, min_bytes=80)
        self.assertEqual(get.call_args.args[0].get_header('Range'), 'bytes=55-')
        self.assertEqual(self.dest.read_bytes(), bytes(range(100)))

    def test_out_of_space_prevents_starting_another_copy_and_preserves_resume(self):
        with patch('shutil.disk_usage', return_value=Mock(free=50)), \
             patch('urllib.request.urlopen', side_effect=[OSError('offline'), full_response(bytes(100))]), \
             self.assertRaisesRegex(RuntimeError, '空间不足'):
            self.installer._download_with_mirrors(self.urls, self.dest, min_bytes=80)
        self.assertEqual((self.root / 'file.part').read_bytes(), bytes(range(60)))
        self.assertFalse(list(self.root.glob('file.*.part')))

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

    def test_short_complete_response_without_length_cannot_poison_next_range(self):
        for declared in (True, False):
            with self.subTest(declared=declared):
                dest = self.root / 'config.json'
                bad = full_response(b'<html>mirror down</html>')
                if not declared:
                    bad.headers.clear()
                with patch('urllib.request.urlopen', return_value=bad), self.assertRaises(RuntimeError):
                    self.installer._download_with_mirrors(self.urls[:1], dest, min_bytes=80)
                self.assertFalse(list(self.root.glob('config.json.*.part')))
                good = b'{"lang_ids":[1]}' + b' ' * 100
                with patch('urllib.request.urlopen', return_value=full_response(good)) as get:
                    self.installer._download_with_mirrors(self.urls[:1], dest, min_bytes=80)
                self.assertIsNone(get.call_args.args[0].get_header('Range'))
                self.assertEqual(dest.read_bytes(), good)

    def test_html_response_never_read_or_appended_to_valid_partial(self):
        for status in (200, 206):
            bad = full_response(b'<html>' * 100) if status == 200 else response(60, 99)
            bad.headers['Content-Type'] = 'Text/HTML; charset=utf-8'
            with self.subTest(status=status), patch('urllib.request.urlopen', return_value=bad), \
                 patch.object(bad, 'read', wraps=bad.read) as read:
                with self.assertRaisesRegex(RuntimeError, 'HTML'):
                    self.download()
                read.assert_not_called()
                self.assertEqual((self.root / 'file.part').read_bytes(), bytes(range(60)))
                self.assertFalse(self.dest.exists())

    def test_interrupted_stream_without_length_retains_real_progress(self):
        for error in (TimeoutError(), IncompleteRead(b''), OSError('interrupted')):
            with self.subTest(error=error):
                partial = full_response(b'')
                partial.headers.clear()
                with patch.object(partial, 'read', side_effect=[bytes(range(37)), error]), \
                     patch('urllib.request.urlopen', return_value=partial), self.assertRaises(RuntimeError):
                    self.download()
                with patch('urllib.request.urlopen', return_value=response(37, 99)) as get:
                    self.assertEqual(self.download().read_bytes(), bytes(range(100)))
                self.assertEqual(get.call_args.args[0].get_header('Range'), 'bytes=37-')

    def test_416_after_cancelled_digest_reuses_only_verified_complete_file(self):
        good = bytes(range(100))
        for saved in (good, bytes(100)):
            with self.subTest(valid=saved == good):
                (self.root / 'file.part').write_bytes(saved)
                (self.root / 'file.part.meta').write_text(self.url, encoding='utf-8')
                replies = [HTTPError(self.url, 416, 'range', {}, None), full_response(good)]
                with patch('urllib.request.urlopen', side_effect=replies) as get:
                    self.installer._download_with_mirrors([('test', self.url)], self.dest, min_bytes=80,
                                                           expected_sha256=hashlib.sha256(good).hexdigest())
                self.assertEqual(get.call_count, 1 if saved == good else 2)
                self.assertEqual(self.dest.read_bytes(), good)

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


def tiny_whisper(*, revision=3, elements=2, dtype=1):
    """Two small tensor records in CTranslate2's Whisper binary layout."""
    def string(value):
        return struct.pack('<H', len(value) + 1) + value + b'\0'

    data = struct.pack('<I', 6) + string(b'WhisperSpec') + struct.pack('<II', revision, 2)
    for name in (b'decoder/weight', b'encoder/weight'):
        data += string(name) + struct.pack('<BIBI', 1, elements, dtype, 2) + b'12'
    return data + struct.pack('<I', 0)


class WhisperFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.settings = {'models': self.root}
        self.target = self.root / 'faster_whisper' / 'medium'
        self.target.mkdir(parents=True)
        self.installer = deps.DependencyInstaller(lambda: self.settings)
        self.profile = {'whisper': [('first', 'https://example.invalid/a/'), ('second', 'https://example.invalid/b/')]}

    def install(self, name, replies):
        with patch.object(deps, 'WHISPER_FILES', [(name, 4)]), \
             patch('urllib.request.urlopen', side_effect=replies) as get:
            self.installer._install_one('whisper_model', self.profile, self.settings)
            self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
        return [call.args[0].full_url for call in get.call_args_list]

    def test_invalid_json_is_repaired_and_retried_before_publication(self):
        for name, good in [('config.json', b'{"lang_ids":[1]}'), ('tokenizer.json', b'{"model":{"type":"BPE"}}')]:
            with self.subTest(name=name), patch.object(deps, 'WHISPER_FILES', [(name, 4)]):
                file = self.target / name
                file.write_bytes(good)
                self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
                bad = b'<html>' + good[6:]
                replacement = self.root / name
                replacement.write_bytes(bad)
                replacement.replace(file)
                self.assertFalse(deps._check_whisper_model(self.settings)['ok'])
                # Exercise structural validation independently of the online hash pins.
                with patch.dict(deps.WHISPER_DOWNLOAD_SHA256, {name: ''}):
                    urls = self.install(name, [full_response(bad), full_response(good)])
                self.assertEqual(urls, [url + name for _, url in self.profile['whisper']])
                self.assertEqual(file.read_bytes(), good)

    def test_invalid_json_import_keeps_previous_config(self):
        (self.root / 'config.json').write_bytes(b'{"Code":503,"Message":"unavailable"}')
        dest = self.target / 'config.json'
        dest.write_bytes(b'{"lang_ids":[1]}')
        with patch.object(deps, 'WHISPER_FILES', [('config.json', 4)]), self.assertRaisesRegex(ValueError, 'config.json'):
            deps.import_local_model('whisper_model', self.root, self.settings)
        self.assertEqual(dest.read_bytes(), b'{"lang_ids":[1]}')

    def test_local_import_checks_the_staged_copy(self):
        source = self.root / 'config.json'
        source.write_bytes(b'{"lang_ids":[1]}')
        copy = shutil.copy2

        def interrupted(src, dest):
            copy(src, dest)
            dest.write_bytes(b'<html>error</html>')

        with patch.object(deps, 'WHISPER_FILES', [('config.json', 4)]), patch.object(shutil, 'copy2', interrupted):
            with self.assertRaisesRegex(ValueError, 'config.json'):
                deps.import_local_model('whisper_model', self.root, self.settings)
        self.assertFalse((self.target / 'config.json').exists())

    def test_wrong_digest_retries_same_size_downloads_including_valid_json(self):
        for name, _ in deps.WHISPER_FILES:
            with self.subTest(name=name):
                self.assertEqual(len(deps.WHISPER_DOWNLOAD_SHA256[name]), 64)
                good = b'{"lang_ids":[1],"model":{"type":"BPE"}}' if name.endswith('.json') else b'verified'
                bad = good.replace(b'[1]', b'[2]') if name.endswith('.json') else bytes(len(good))
                with patch.dict(deps.WHISPER_DOWNLOAD_SHA256, {name: hashlib.sha256(good).hexdigest()}):
                    urls = self.install(name, [full_response(bad), full_response(good)])
                self.assertEqual(urls, [url + name for _, url in self.profile['whisper']])
                self.assertEqual((self.target / name).read_bytes(), good)

    def test_old_unmarked_weights_require_complete_whisper_records(self):
        model = self.target / 'model.bin'
        good = tiny_whisper()

        def check(data):
            # Match the installer's replacement. Rapid in-place writes of equal
            # length can share the same Windows timestamps and hit the cache.
            staged = self.root / 'model.bin'
            staged.write_bytes(data)
            staged.replace(model)
            return deps._check_whisper_model(self.settings)['ok']

        with patch.object(deps, 'WHISPER_FILES', [('model.bin', 10)]):
            for data in (bytes(len(good)), good[:-8], good + b'junk', good.replace(b'encoder', b'decoder'),
                         tiny_whisper(revision=65535), tiny_whisper(elements=4), tiny_whisper(dtype=9)):
                self.assertFalse(check(data))
            self.assertTrue(check(good))
            (self.target / deps.WHISPER_RECEIPT).write_text('null', encoding='utf-8')
            self.assertFalse(deps._check_whisper_model(self.settings)['ok'])

    def test_official_receipt_avoids_polling_hashes_and_detects_same_size_changes(self):
        model = self.target / 'model.bin'
        good = tiny_whisper()
        digest = hashlib.sha256(good).hexdigest()
        with patch.object(deps, 'WHISPER_FILES', [('model.bin', 10)]), \
             patch.dict(deps.WHISPER_DOWNLOAD_SHA256, {'model.bin': digest}):
            self.install('model.bin', [full_response(good)])
            self.assertEqual(json.loads((self.target / deps.WHISPER_RECEIPT).read_text())['source'], 'official')
            with patch.object(deps, '_sha256', wraps=deps._sha256) as sha:
                # Even a new process can reuse an unchanged receipt.
                with patch.object(deps, '_WHISPER_CHECK', None):
                    for _ in range(2):
                        self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
                sha.assert_not_called()
                self.assertTrue(deps._check_whisper_model(self.settings, force_probe=True)['ok'])
                sha.assert_called_once()
                changed = self.root / 'replacement'
                changed.write_bytes(good.replace(b'12', b'34'))
                changed.replace(model)
                for _ in range(2):
                    self.assertFalse(deps._check_whisper_model(self.settings)['ok'])
                self.assertEqual(sha.call_count, 2)
            self.assertEqual(len(self.install('model.bin', [full_response(good)])), 1)
            self.assertEqual(model.read_bytes(), good)

    def test_custom_import_keeps_its_own_digest_and_rejects_corrupt_replacements(self):
        good = tiny_whisper()
        source = self.root / 'model.bin'
        model = self.target / 'model.bin'
        source.write_bytes(good)
        with patch.object(deps, 'WHISPER_FILES', [('model.bin', 10)]):
            deps.import_local_model('whisper_model', self.root, self.settings)
            self.assertTrue(deps._check_whisper_model(self.settings, force_probe=True)['ok'])
            record = json.loads((self.target / deps.WHISPER_RECEIPT).read_text())
            self.assertEqual(record['source'], 'local')
            self.assertEqual(record['sha256'], hashlib.sha256(good).hexdigest())
            source.write_bytes(bytes(len(good)))
            with self.assertRaisesRegex(ValueError, 'model.bin'):
                deps.import_local_model('whisper_model', self.root, self.settings)
            self.assertEqual(model.read_bytes(), good)
            self.assertTrue(deps._check_whisper_model(self.settings)['ok'])

    def test_receipt_failure_rolls_back_the_previous_weights(self):
        old = self.target / 'model.bin'
        old.write_bytes(tiny_whisper())
        (self.root / 'model.bin').write_bytes(tiny_whisper().replace(b'12', b'34'))
        replace = Path.replace

        def block_receipt(path, target):
            if target.name == deps.WHISPER_RECEIPT:
                raise PermissionError('read-only')
            return replace(path, target)

        with patch.object(deps, 'WHISPER_FILES', [('model.bin', 10)]), \
             patch.object(Path, 'replace', block_receipt), self.assertRaises(PermissionError):
            deps.import_local_model('whisper_model', self.root, self.settings)
        self.assertEqual(old.read_bytes(), tiny_whisper())

    def test_online_receipt_replace_failure_rolls_back_and_cleans_temporary_file(self):
        old = tiny_whisper()
        new = old.replace(b'12', b'34')
        self.enterContext(patch.object(deps, 'WHISPER_FILES', [('model.bin', 10)]))
        (self.root / 'model.bin').write_bytes(old)
        deps.import_local_model('whisper_model', self.root, self.settings)
        receipt = self.target / deps.WHISPER_RECEIPT
        original = receipt.read_bytes()
        replace = Path.replace
        attempted = []

        def block_receipt(path, target):
            if target == receipt:
                attempted.append(path)
                raise PermissionError('receipt in use')
            return replace(path, target)

        with patch.dict(deps.WHISPER_DOWNLOAD_SHA256, {'model.bin': hashlib.sha256(new).hexdigest()}), \
             patch('urllib.request.urlopen', return_value=full_response(new)), \
             patch.object(Path, 'replace', block_receipt), self.assertRaisesRegex(PermissionError, 'receipt in use'):
            self.installer._install_one('whisper_model', self.profile, self.settings, force=True)
        self.assertEqual(len(attempted), 1)
        self.assertFalse(attempted[0].exists())
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual((self.target / 'model.bin').read_bytes(), old)

    def moved_model(self):
        self.enterContext(patch.object(deps, 'WHISPER_FILES', [('model.bin', 10)]))
        source = self.root / 'model.bin'
        source.write_bytes(tiny_whisper())
        deps.import_local_model('whisper_model', self.root, self.settings)
        model = self.target / 'model.bin'
        # Replace with a byte-identical copy carrying a different file identity.
        shutil.copy2(model, source)
        source.replace(model)
        return model, self.target / deps.WHISPER_RECEIPT

    def test_moved_weights_refresh_identity_only_once_across_restarts(self):
        model, receipt = self.moved_model()
        original = json.loads(receipt.read_text(encoding='utf-8'))
        identity = list(deps._model_identity(model.stat()))
        self.assertNotEqual(original['identity'], identity)
        with patch.object(deps, '_sha256', wraps=deps._sha256) as sha:
            self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
            self.assertEqual(json.loads(receipt.read_text(encoding='utf-8')), dict(original, identity=identity))
            with patch.object(deps, '_WHISPER_CHECK', None):
                self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
                sha.assert_called_once()
                self.assertTrue(deps._check_whisper_model(self.settings, force_probe=True)['ok'])
                self.assertEqual(sha.call_count, 2)

    def test_read_only_receipt_does_not_disable_verified_moved_weights(self):
        _, receipt = self.moved_model()
        original = receipt.read_bytes()
        with patch.object(Path, 'replace', side_effect=PermissionError('read-only')) as replace, \
             patch.object(deps, '_sha256', wraps=deps._sha256) as sha:
            for _ in range(2):
                self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
            sha.assert_called_once()
            replace.assert_called_once()
        self.assertEqual(receipt.read_bytes(), original)
        self.assertEqual(list(self.target.glob('*.tmp')), [])

    def test_check_uses_the_weights_present_after_waiting_for_install(self):
        model, receipt = self.moved_model()
        replacement = self.root / 'replacement'
        shutil.copy2(model, replacement)
        # Finish a concurrent replacement just as the check acquires the lock.
        with patch.object(deps, '_WHISPER_LOCK') as lock:
            lock.__enter__.side_effect = lambda: replacement.replace(model)
            self.assertTrue(deps._check_whisper_model(self.settings)['ok'])
        self.assertEqual(json.loads(receipt.read_bytes())['identity'], list(deps._model_identity(model.stat())))

    def test_replacement_during_hash_never_refreshes_receipt(self):
        model, receipt = self.moved_model()
        original = receipt.read_bytes()
        digest = deps._sha256

        def replace_after_hash(path):
            value = digest(path)
            other = self.root / 'other'
            other.write_bytes(tiny_whisper().replace(b'12', b'34'))
            other.replace(model)
            return value

        with patch.object(deps, '_sha256', side_effect=replace_after_hash):
            self.assertFalse(deps._check_whisper_model(self.settings)['ok'])
        self.assertFalse(deps._check_whisper_model(self.settings)['ok'])
        self.assertEqual(receipt.read_bytes(), original)

    def test_concurrent_receipt_change_is_not_overwritten_after_hashing(self):
        _, receipt = self.moved_model()
        digest = deps._sha256

        def change_receipt(path):
            value = digest(path)
            receipt.write_text('{"source": "replaced"}', encoding='utf-8')
            return value

        with patch.object(deps, '_sha256', side_effect=change_receipt):
            self.assertFalse(deps._check_whisper_model(self.settings)['ok'])
        self.assertEqual(json.loads(receipt.read_text(encoding='utf-8')), {'source': 'replaced'})

    def test_size_is_download_estimate_when_incomplete_and_disk_size_when_ready(self):
        sizes = deps.WHISPER_DOWNLOAD_BYTES
        for absent in (set(sizes), {'model.bin'}, {'config.json'}, {'tokenizer.json', 'vocabulary.txt'}, set()):
            with self.subTest(absent=absent), patch.object(deps, '_whisper_file_size',
                    side_effect=lambda path, *_: 0 if path.name in absent else 500_000):
                status = deps._check_whisper_model(self.settings)
                expected = sum(sizes[name] for name in absent) if absent else len(sizes) * 500_000
                self.assertAlmostEqual(status['size_mb'], expected / 1024**2, places=4)
                self.assertEqual(status['ok'], not absent)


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

    def test_replacement_during_verification_is_not_cached_or_reported_ready(self):
        self.dest.write_bytes(self.good)
        replacement = self.root / 'other.th'
        replacement.write_bytes(self.bad)
        digest = deps._sha256

        def replace_after_read(path, event):
            result = digest(path, event)
            replacement.replace(path)
            return result

        with patch.object(deps, '_sha256', side_effect=replace_after_read):
            status = deps._check_demucs_model(self.settings)
        self.assertFalse(status['ok'])
        self.assertIn('变化', status['detail'])
        self.assertIsNone(deps._VERIFIED_DEMUCS)
        self.assertFalse(deps._check_demucs_model(self.settings)['ok'])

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

    def test_416_rechecks_complete_demucs_partial_before_restarting(self):
        url = self.profile['demucs'][0][1]
        for data in (self.good, self.bad):
            with self.subTest(valid=data == self.good):
                staged = self.dest.with_suffix('.installing')
                staged.with_suffix('.installing.part').write_bytes(data)
                staged.with_suffix('.installing.part.meta').write_text(url, encoding='utf-8')
                replies = [HTTPError(url, 416, 'range', {}, None), full_response(self.good)]
                with patch('urllib.request.urlopen', side_effect=replies) as get:
                    self.installer._install_one('demucs_model', self.profile, self.settings, force=True)
                self.assertEqual(get.call_count, 1 if data == self.good else 2)
                self.assertEqual(get.call_args_list[0].args[0].get_header('Range'), 'bytes=100-')
                self.assertEqual(self.dest.read_bytes(), self.good)

    def test_416_cancelling_demucs_recheck_keeps_complete_partial(self):
        url = self.profile['demucs'][0][1]
        saved = self.dest.with_suffix('.installing.part')
        saved.write_bytes(self.good)
        self.dest.with_suffix('.installing.part.meta').write_text(url, encoding='utf-8')

        def cancel(path, event):
            event.set()
            raise RuntimeError('用户已取消校验。')

        with patch('urllib.request.urlopen', side_effect=HTTPError(url, 416, 'range', {}, None)) as get, \
             patch.object(deps, '_sha256', side_effect=cancel), self.assertRaisesRegex(RuntimeError, '取消'):
            self.installer._install_one('demucs_model', self.profile, self.settings, force=True)
        get.assert_called_once()
        self.assertEqual(saved.read_bytes(), self.good)
        self.assertFalse(self.dest.exists())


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
        self.enterContext(patch.object(deps, 'BASE', self.bin.parent))
        self.enterContext(patch.object(deps, 'FFMPEG_MIN_BYTES', 1))
        self.update = Mock()
        self.installer = deps.DependencyInstaller(lambda: {}, settings_updater=self.update)
        self.profile = {'ffmpeg': [('a', 'https://example.invalid/a'), ('b', 'https://example.invalid/b')]}

    @staticmethod
    def archive(include_probe=True, content=b'new'):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w') as zf:
            zf.writestr('bin/ffmpeg.exe', content)
            if include_probe:
                zf.writestr('bin/ffprobe.exe', content)
            zf.writestr('readme.txt', b'unused')
        return buf.getvalue()

    def test_bad_zip_crc_missing_member_and_failed_binary_check_retry_next_mirror(self):
        good = self.archive()
        valid = {'ffmpeg': str(self.bin / 'ffmpeg.exe'), 'version': 'new'}
        for kind, bad in [('zip', b'not a zip'), ('crc', good.replace(b'unused', b'broken')),
                          ('missing', self.archive(False)), ('binary', good)]:
            replies = [full_response(bad), full_response(good)]
            checks = [ValueError('invalid executable'), valid, valid] if kind == 'binary' else [valid, valid]
            with self.subTest(failure=kind), patch('urllib.request.urlopen', side_effect=replies) as get, \
                 patch.object(deps, 'test_ffmpeg_pair', side_effect=checks):
                self.installer._install_one('ffmpeg', self.profile, {})
                self.assertEqual([call.args[0].full_url for call in get.call_args_list],
                                 [url for _, url in self.profile['ffmpeg']])
                for name in ('ffmpeg.exe', 'ffprobe.exe'):
                    self.assertEqual((self.bin / name).read_bytes(), b'new')

    def test_unlaunchable_ffmpeg_or_ffprobe_retries_next_mirror(self):
        bad, good = self.archive(content=b'bad'), self.archive()
        for tool in ('ffmpeg.exe', 'ffprobe.exe'):
            errors = [OSError(errno.ENOEXEC, 'Exec format error'), TimeoutExpired(tool, 6)]
            for code in (193, 216):
                error = OSError(f'WinError {code}')
                error.winerror = code  # Also exercise Windows errors on Linux.
                errors.append(error)

            for error in errors:
                def run(cmd, *, timeout, executable=tool, failure=error):
                    path = Path(cmd[0])
                    if path.name == executable and path.read_bytes() == b'bad':
                        raise failure
                    return Mock(returncode=0, stdout='FFmpeg available')

                replies = [full_response(bad), full_response(good)]
                with self.subTest(tool=tool, error=str(error)), patch.object(deps, '_run_hidden', side_effect=run), \
                     patch('urllib.request.urlopen', side_effect=replies) as get:
                    self.update.reset_mock()
                    self.installer._install_one('ffmpeg', self.profile, {})
                    self.assertEqual([call.args[0].full_url for call in get.call_args_list],
                                     [url for _, url in self.profile['ffmpeg']])
                    for name in ('ffmpeg.exe', 'ffprobe.exe'):
                        self.assertEqual((self.bin / name).read_bytes(), b'new')
                    installed = str((self.bin / 'ffmpeg.exe').resolve())
                    self.update.assert_called_once_with({'custom_ffmpeg': '', 'ffmpeg': installed})

    def test_all_invalid_archives_keep_old_binaries(self):
        with patch('urllib.request.urlopen', side_effect=[full_response(b'zip'), full_response(self.archive(False))]), \
             self.assertRaisesRegex(RuntimeError, 'ffprobe.exe'):
            self.installer._install_one('ffmpeg', self.profile, {})
        self.update.assert_not_called()
        for name in ('ffmpeg.exe', 'ffprobe.exe'):
            self.assertEqual((self.bin / name).read_bytes(), b'old')

    def test_local_write_failure_does_not_switch_ffmpeg_mirror(self):
        open_path = Path.open

        def fail_extraction(path, *args, **kwargs):
            if path.name == 'ffprobe.exe' and path.parent.name == 'stage':
                raise PermissionError('in use')
            return open_path(path, *args, **kwargs)

        with patch.object(Path, 'open', fail_extraction), \
             patch('urllib.request.urlopen', return_value=full_response(self.archive())) as get, \
             self.assertRaisesRegex(RuntimeError, '读写 FFmpeg'):
            self.installer._install_one('ffmpeg', self.profile, {})
        get.assert_called_once()
        self.update.assert_not_called()

    def test_cancel_during_ffmpeg_validation_stops_before_installing(self):
        def cancel(stage):
            self.installer.cancel_event.set()

        with patch.object(deps, 'test_ffmpeg_pair', side_effect=cancel), \
             patch('urllib.request.urlopen', return_value=full_response(self.archive())) as get, \
             self.assertRaisesRegex(RuntimeError, '取消'):
            self.installer._install_one('ffmpeg', self.profile, {})
        get.assert_called_once()
        self.assertEqual((self.bin / 'ffmpeg.exe').read_bytes(), b'old')
        self.update.assert_not_called()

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
