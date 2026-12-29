"""Miraa assistant WebUI server and local API controller."""
from collections import OrderedDict
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
import base64
import ctypes
import hmac
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser

import app_update
from dependency_manager import (
    DependencyError,
    DependencyInstaller,
    check_all_dependencies,
    classify_runtime_error,
    configure_ffmpeg,
    diagnose_for_action,
    import_local_model,
    sync_active_ffmpeg,
)
from drop_protocol import DropServer, Material, network_addresses
from library import report_items, scan_library
from review import MEDIA_TYPES, Review
from runtime_config import load_settings, save_settings
from workflow import BASE, VERSION, input_tracks, now, read_json, write_json

DEFAULT_PORT = 18765
MAX_LOGS = 300
UPLOAD_MAX_BYTES = 64 * 1024 * 1024
STREAM_UPLOAD_MAX_BYTES = 16 * 1024 * 1024 * 1024
UPLOAD_INPUT_TTL_SECONDS = 24 * 3600

VIDEO_TYPES = [('视频 / 音频', '*.mp4 *.mkv *.webm *.mov *.avi *.m4a *.mp3 *.wav *.flac'), ('所有文件', '*.*')]
SUBTITLE_TYPES = [('字幕 LRC / SRT', '*.lrc *.srt'), ('所有文件', '*.*')]
JSON_TYPES = [('原生逐词字幕', '*.json'), ('所有文件', '*.*')]
SRT_TYPES = [('中文 SRT', '*.srt'), ('所有文件', '*.*')]
REPORT_TYPES = [('处理报告', '*.json'), ('所有文件', '*.*')]
FFMPEG_TYPES = [('FFmpeg 可执行文件', 'ffmpeg.exe'), ('可执行文件', '*.exe'), ('所有文件', '*.*')]
PTH_TYPES = [('Demucs 权重文件', '*.th *.pt *.pth'), ('所有文件', '*.*')]


def clean_path_str(value):
    text = str(value or '').strip()
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"') or (text[0] == "'" and text[-1] == "'")):
        text = text[1:-1].strip()
    return text


def sanitize_filename(name):
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', Path(name or 'file').name).strip(' .')
    return cleaned[:120] or 'upload_file'


class WebController:
    def __init__(self, on_shutdown=None, update_result=None):
        self.on_shutdown = on_shutdown
        self.lock = threading.RLock()
        self.state_sequence = 0
        self.dialog_lock = threading.Lock()
        self.log_lock = threading.Lock()
        self.media_tickets = OrderedDict()

        self.settings = load_settings()
        sync_active_ffmpeg(self.settings)
        self.output = BASE / 'output'
        self.output.mkdir(exist_ok=True)
        (BASE / 'logs').mkdir(exist_ok=True)

        adv_path = BASE / 'advanced_queue.json'
        self.manual = read_json(adv_path) if adv_path.exists() else []
        if not isinstance(self.manual, list):
            self.manual = []
        self.manual_revision = 0

        self.jobs = []
        self.processing = False
        self.process = None
        self.cancel_file = None
        self.fatal_error = ''
        self.progress = 0.0
        self.status = '选好视频和字幕后点击“开始处理”，完成后到“投送”页面传到手机。'

        self.library_root = str(self.output)
        self.library_items = []
        self.library_errors = []
        self.checked = set()
        self.scanning = False
        self.scan_generation = 0
        self.library_revision = 0
        self.library_pending = True

        self.server = None
        self.share_revision = 0
        self.sharing_preparing = False
        self.share_cancel = threading.Event()
        self.share_status = '尚未投送'
        self.share_name = ''
        self.transfer_log = None

        self.addresses = []
        self.selected_address = self.settings.get('address', '')
        self.address_user_chosen = bool(self.selected_address)
        self.logs = []
        self.closing = False
        self.active_writes = 0
        self.available_release = None
        self.pending_update = None
        self.update = {'phase': 'idle', 'result': update_result}
        self.last_dep_error = None
        self.init_cache = None
        self.installer = DependencyInstaller(
            self._get_settings_snapshot,
            on_complete=self._on_install_complete,
            settings_updater=self._update_settings_from_installer,
        )

        self.cleanup_old_uploads()
        self.refresh_network()
        self.refresh_library()
        # The page requests /api/init/status after rendering. Don't block startup
        # on importing the entire inference stack at launch.
        if self.settings.get('check_updates') is True and not update_result:
            self.check_updates()

    def check_updates(self):
        with self.lock:
            if self.closing or self.update['phase'] in ('checking', 'installing'):
                raise ValueError('请等待当前操作完成。')
            self.available_release = None
            self.update = {'phase': 'checking'}

        def check():
            try:
                release = app_update.latest()
                with self.lock:
                    self.available_release = release if release.newer() else None
                    self.update = {'phase': 'available' if release.newer() else 'current',
                                   'version': release.version, 'size': release.size}
            except Exception as error:
                with self.lock:
                    self.update = {'phase': 'error', 'error': f'检查失败，请稍后重试。{error}'}

        threading.Thread(target=check, daemon=True).start()
        return self.get_state()

    def install_update(self, version):
        with self.lock:
            release = self.available_release
            if (self.closing or self.update['phase'] != 'available' or not release
                    or version != release.version or not release.newer()):
                raise ValueError('请重新检查更新并确认版本。')
            if (self.active_writes or self.processing or self.server or self.sharing_preparing
                    or self.installer.get_state()['active']):
                raise ValueError('请先完成当前操作、停止投送并等待依赖安装结束。')
            if any(job['status'] != '完成' for job in self.jobs):
                raise ValueError('请先处理或移除未完成的队列任务，避免重启后丢失。')
            if (BASE / '.git').exists():
                raise ValueError('当前目录是 Git 工作区，请用 Git 更新以保留本地改动。')
            if not self.on_shutdown:
                raise ValueError('当前启动方式不支持自动重启。')
            self.update = {**self.update, 'phase': 'installing', 'error': ''}

        def prepare():
            try:
                files = app_update.download(release)
            except Exception as error:
                with self.lock:
                    self.update.update(phase='available', error=f'更新未安装，请重试。{error}')
                return
            with self.lock:
                self.pending_update = (release.version, files)
                self.closing = True
                self.update['phase'] = 'restarting'
            self.on_shutdown()

        threading.Thread(target=prepare, daemon=True).start()
        return self.get_state()

    def _get_settings_snapshot(self):
        with self.lock:
            return dict(self.settings)

    def _update_settings_from_installer(self, updates):
        with self.lock:
            self.settings.update(updates)
            save_settings(self.settings)

    def _on_install_complete(self):
        self.refresh_network(prefer_best=not self.address_user_chosen)
        # DependencyInstaller invalidates the import cache before this callback.
        self.refresh_init_status()

    def refresh_init_status(self, force_probe=False):
        with self.lock:
            settings_snap = dict(self.settings)
            initialized = bool(self.settings.get('initialized', False))
            custom_ffmpeg = self.settings.get('custom_ffmpeg', '')
        status = check_all_dependencies(settings_snap, force_probe=force_probe)
        by_id = {c['id']: c for c in status['components']}
        has_config = (BASE / 'settings.json').is_file()
        status['should_open_wizard'] = (not has_config) or (not initialized)
        status['custom_ffmpeg'] = custom_ffmpeg
        status['installer'] = self.installer.get_state()
        with self.lock:
            if by_id['ffmpeg']['ok']:
                self.settings['ffmpeg'] = by_id['ffmpeg']['path']
            if by_id['python_transfer']['ok']:
                self.settings['python'] = by_id['python_transfer']['path']
            self.init_cache = status
            if status['summary']['all_core_ready']:
                self.last_dep_error = None
        return status

    def _referenced_upload_dirs(self):
        upload_root = (BASE / 'cache' / 'webui_inputs').resolve()
        referenced = set()
        with self.lock:
            candidates = list(self.manual) + list(self.jobs)
        try:
            lib_items, _ = scan_library(self.output)
            candidates.extend(item['entry'] for item in lib_items)
        except Exception:
            pass
        for entry in candidates:
            for key in ('video', 'subtitle', 'japanese', 'chinese'):
                raw = entry.get(key)
                if not raw:
                    continue
                try:
                    p = Path(raw).resolve()
                    if p.is_relative_to(upload_root):
                        rel = p.relative_to(upload_root)
                        if rel.parts:
                            referenced.add(upload_root / rel.parts[0])
                except Exception:
                    pass
        return referenced

    def cleanup_old_uploads(self):
        root = (BASE / 'cache' / 'webui_inputs').resolve()
        if not root.is_dir():
            return
        protected = self._referenced_upload_dirs()
        cutoff = time.time() - UPLOAD_INPUT_TTL_SECONDS
        try:
            for item in root.iterdir():
                try:
                    if item.resolve() in protected:
                        continue
                    if item.stat().st_mtime < cutoff:
                        if item.is_dir():
                            shutil.rmtree(item, ignore_errors=True)
                        else:
                            item.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass

    def note(self, text):
        entry = f"{now().strftime('%H:%M:%S')}  {text}"
        with self.lock:
            self.logs.append(entry)
            if len(self.logs) > MAX_LOGS:
                self.logs = self.logs[-MAX_LOGS:]

    @staticmethod
    def job_key(job):
        return tuple(job.get(key, '') for key in ('video', 'layout', 'subtitle', 'japanese', 'chinese'))

    def get_state(self):
        with self.lock:
            # Background polls and user actions can arrive at the browser out of order.
            self.state_sequence += 1
            return {
                'version': VERSION,
                'pid': os.getpid(),
                'sequence': self.state_sequence,
                'update': dict(self.update),
                'settings': {
                    'device_name': self.settings.get('device_name', 'Miraa助手'),
                    'address': self.selected_address,
                    'copy_video': bool(self.settings.get('copy_video', True)),
                    'mode': self.settings.get('mode', 'song'),
                    'check_updates': self.settings.get('check_updates') is True,
                },
                'addresses': [{'label': label, 'address': addr} for label, addr in self.addresses],
                'jobs': [dict(job) for job in self.jobs],
                'processing': self.processing,
                'progress': round(self.progress, 2),
                'status': self.status,
                'output_root': str(self.output),
                'library_root': self.library_root,
                'library_revision': self.library_revision,
                'library_pending': self.library_pending,
                'library_items': self.library_items,
                'library_errors': self.library_errors,
                'scanning': self.scanning,
                'checked': sorted(self.checked),
                'sharing': self.server is not None,
                'share_revision': self.share_revision,
                'sharing_preparing': self.sharing_preparing,
                'share_status': self.share_status,
                'share_name': self.share_name,
                'manual': [dict(item) for item in self.manual],
                'manual_revision': self.manual_revision,
                'logs': list(self.logs),
                'initialized': bool(self.settings.get('initialized', False)) and (BASE / 'settings.json').is_file(),
                'installer': self.installer.get_state(),
                'last_dep_error': self.last_dep_error,
                'dep_summary': self.init_cache['summary'] if self.init_cache else None,
            }

    def refresh_network(self, preferred=None, prefer_best=False):
        with self.lock:
            if self.server or self.sharing_preparing:
                return self.addresses
        found = network_addresses()
        with self.lock:
            self.addresses = found
            valid = {addr for _, addr in found}
            pref = str(preferred or '').strip()
            if pref and pref in valid:
                self.selected_address = pref
                self.address_user_chosen = True
            elif prefer_best and not self.address_user_chosen:
                self.selected_address = found[0][1] if found else ''
            elif self.selected_address not in valid or (
                not self.address_user_chosen and found and found[0][1].startswith('192.168.') and not self.selected_address.startswith('192.168.')
            ):
                saved = self.settings.get('address', '')
                if saved in valid:
                    self.selected_address = saved
                else:
                    self.selected_address = found[0][1] if found else ''
            return list(self.addresses)

    def _apply_settings(self, payload, persist=True):
        with self.lock:
            if 'device_name' in payload:
                self.settings['device_name'] = str(payload['device_name']).strip() or 'Miraa助手'
            if 'copy_video' in payload:
                self.settings['copy_video'] = bool(payload['copy_video'])
            if 'mode' in payload and payload['mode'] in ('song', 'dialogue'):
                self.settings['mode'] = payload['mode']
            if 'mirror_profile' in payload:
                self.settings['mirror_profile'] = str(payload['mirror_profile']).strip() or 'auto_cn'
            if 'initialized' in payload:
                self.settings['initialized'] = bool(payload['initialized'])
            if 'address' in payload:
                addr = str(payload['address']).strip()
                self.selected_address = addr
                self.address_user_chosen = bool(addr)
                self.settings['address'] = addr
            elif self.selected_address and self.address_user_chosen:
                self.settings['address'] = self.selected_address
            if persist:
                save_settings(self.settings)
                write_json(BASE / 'advanced_queue.json', self.manual)

    def add_job(self, payload):
        layout = payload.get('layout', 'bilingual')
        data = {
            'video': clean_path_str(payload.get('video', '')),
            'layout': layout,
        }
        if layout == 'bilingual':
            data['subtitle'] = clean_path_str(payload.get('subtitle', ''))
        else:
            data['japanese'] = clean_path_str(payload.get('japanese', ''))
            data['chinese'] = clean_path_str(payload.get('chinese', ''))
        input_tracks(data)
        with self.lock:
            if self.processing:
                raise ValueError('正在处理任务，请稍候再修改队列。')
            if not any(self.job_key(job) == self.job_key(data) for job in self.jobs):
                self.jobs.append(dict(
                    data,
                    id=uuid.uuid4().hex,
                    title=Path(data['video']).name,
                    status='待处理',
                ))
        return self.get_state()

    def remove_jobs(self, ids):
        target = set(ids or [])
        with self.lock:
            if self.processing:
                raise ValueError('正在处理任务，无法移除队列项。')
            self.jobs = [job for job in self.jobs if job['id'] not in target]
        return self.get_state()

    def start_processing(self, payload):
        if 'settings' in payload and isinstance(payload['settings'], dict):
            self._apply_settings(payload['settings'], persist=True)
        else:
            self._apply_settings({}, persist=True)
        self.last_dep_error = None
        diagnose_for_action('process', self.settings, mode=self.settings.get('mode', 'song'))

        draft = payload.get('draft') or {}
        if clean_path_str(draft.get('video', '')):
            self.add_job(draft)

        with self.lock:
            if self.processing:
                raise ValueError('已有处理任务正在运行。')
            if self.installer.get_state()['active']:
                raise ValueError('请等待依赖安装完成。')
            pending = [job for job in self.jobs if job['status'] not in ('完成',)]
            if not pending:
                raise ValueError('请添加视频和字幕。已完成的任务可移除后重新添加。')
            for job in pending:
                input_tracks(job)
            token = now().strftime('%Y%m%d_%H%M%S_%f')
            cancel_file = BASE / 'logs' / (token + '.cancel')
            manifest = BASE / 'logs' / (token + '.json')
            write_json(manifest, {
                'jobs': pending,
                'settings': self.settings,
                'output': str(self.output),
                'cancel_file': str(cancel_file),
            })
            py_exe = Path(self.settings['python'])
            py_flags = ['-I'] if py_exe.is_relative_to(BASE) else []
            process = subprocess.Popen(
                [str(py_exe), *py_flags, '-X', 'utf8', '-u', str(BASE / 'process_worker.py'), str(manifest)],
                cwd=BASE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            self.processing = True
            self.process = process
            self.cancel_file = cancel_file
            self.fatal_error = ''
            self.progress = 0.0
            for job in pending:
                job['status'] = '排队中'
            self.status = '正在开始处理，首次加载模型可能需要几十秒，请稍候…'

        def read_worker():
            log_path = BASE / 'logs' / (token + '.log')
            with log_path.open('w', encoding='utf-8') as stream:
                for line in process.stdout:
                    stream.write(line)
                    stream.flush()
                    try:
                        event = json.loads(line)
                        if isinstance(event, dict) and 'event' in event:
                            self._handle_processing_event(event)
                    except ValueError:
                        pass
            code = process.wait()
            self._handle_processing_event({'event': 'exited', 'code': code})

        threading.Thread(target=read_worker, daemon=True).start()
        return self.get_state()

    def _handle_processing_event(self, event):
        kind = event.get('event')
        should_refresh = False
        with self.lock:
            job = next((item for item in self.jobs if item['id'] == event.get('job')), None)
            if kind in ('started', 'progress'):
                msg = event.get('message', '处理中')
                self.status = msg
                if job:
                    job['status'] = msg
                if event.get('total'):
                    self.progress = event.get('done', 0) / event['total'] * 100
            elif kind == 'complete':
                if job:
                    job['status'] = '完成'
                    job['output'] = event.get('output', '')
                self.status = '已保存：' + event.get('output', '')
                should_refresh = True
            elif kind in ('failed', 'cancelled'):
                msg = event.get('message', '已停止处理')
                if job:
                    job['status'] = '失败' if kind == 'failed' else '已停止'
                self.status = msg
                self.logs.append(f"{now().strftime('%H:%M:%S')}  {msg}")
                if kind == 'failed':
                    dep_err = classify_runtime_error(msg, self.settings, mode=self.settings.get('mode', 'song'))
                    if dep_err:
                        self.last_dep_error = {
                            'component': dep_err.component,
                            'title': dep_err.title,
                            'message': dep_err.message,
                        }
                        self.status = dep_err.message
            elif kind == 'fatal':
                self.fatal_error = event.get('message', '未知错误')
                self.status = '处理失败：' + self.fatal_error
                self.logs.append(f"{now().strftime('%H:%M:%S')}  处理失败：{self.fatal_error}")
                dep_err = classify_runtime_error(self.fatal_error, self.settings, mode=self.settings.get('mode', 'song'))
                if dep_err:
                    self.last_dep_error = {
                        'component': dep_err.component,
                        'title': dep_err.title,
                        'message': dep_err.message,
                    }
                    self.status = dep_err.message
            elif kind == 'finished':
                if event.get('status') == 'complete':
                    self.status = f'已完成 {event.get("successes", 0)} 项。可直接投送，也可以前往“试听”校对。'
                    self.progress = 100.0
                else:
                    self.status = '已结束处理；未完成的任务可查看结果目录中的说明。'
                    self.progress = 0.0
            elif kind == 'exited':
                self.processing = False
                self.process = None
                for item in self.jobs:
                    if item['status'] not in ('完成', '失败', '已停止'):
                        item['status'] = '已停止'
                if event.get('code') and not self.fatal_error:
                    self.status = '处理未完成，请查看 logs 文件夹中的运行日志。'
                should_refresh = True
            if len(self.logs) > MAX_LOGS:
                self.logs = self.logs[-MAX_LOGS:]
        if should_refresh:
            self.refresh_library()

    def cancel_processing(self):
        with self.lock:
            if not self.processing or not self.cancel_file:
                return self.get_state()
            self.cancel_file.write_text('cancel', encoding='utf-8')
            self.status = '已请求停止，将在当前处理片段结束后停止。'
        return self.get_state()

    def refresh_library(self, root=None):
        with self.lock:
            if root is not None:
                cleaned = clean_path_str(root)
                if not cleaned:
                    cleaned = str(self.output)
                if cleaned != self.library_root:
                    # Invalidate the old directory atomically. Ordinary background
                    # refreshes of the same directory keep the current selection.
                    self.library_root = cleaned
                    self.library_revision += 1
                    self.library_pending = True
                    self.library_items = []
                    self.library_errors = []
                    self.checked.clear()
            target_root = self.library_root
            self.scan_generation += 1
            generation = self.scan_generation
            self.scanning = True

        def work():
            try:
                items, errors = scan_library(target_root)
            except Exception as error:
                items, errors = [], [str(error)]
            with self.lock:
                if generation != self.scan_generation:
                    return
                self.scanning = False
                if target_root != self.library_root:
                    return
                self.library_items = items
                self.library_errors = errors
                self.library_pending = False
                ready_ids = {item['id'] for item in items if item['ready']}
                self.checked.intersection_update(ready_ids)

        threading.Thread(target=work, daemon=True).start()
        return self.get_state()

    def _check_library(self, revision):
        if self.library_pending:
            raise ValueError('正在扫描新目录，请稍候。')
        if type(revision) is not int or revision != self.library_revision:
            raise ValueError('素材目录已切换，请确认当前目录后重试。')

    def update_checked(self, action, item_id, revision):
        with self.lock:
            self._check_library(revision)
            ready_ids = {item['id'] for item in self.library_items if item['ready']}
            if action == 'all':
                self.checked = set(ready_ids)
            elif action == 'clear':
                self.checked.clear()
            elif action == 'toggle' and item_id in ready_ids:
                if item_id in self.checked:
                    self.checked.remove(item_id)
                else:
                    self.checked.add(item_id)
            elif action == 'set' and isinstance(item_id, list):
                self.checked = set(item_id) & ready_ids
        return self.get_state()

    def open_folder(self, path=None):
        target = Path(clean_path_str(path) or self.output).resolve()
        if not target.is_dir():
            raise ValueError(f'目录不存在：{target}')
        os.startfile(str(target))
        return {'ok': True}

    def _validate_manual_entry(self, payload):
        entry = {
            'title': str(payload.get('title', '')).strip(),
            'video': clean_path_str(payload.get('video', '')),
            'japanese': clean_path_str(payload.get('japanese', '')),
            'chinese': clean_path_str(payload.get('chinese', '')),
            'sync_chinese': bool(payload.get('sync_chinese', True)),
        }
        for key, label in (('video', '视频'), ('japanese', '日语逐词 JSON')):
            if not entry[key] or not Path(entry[key]).is_file():
                raise ValueError(f'请选择存在的{label}文件。')
        if entry['chinese'] and not Path(entry['chinese']).is_file():
            raise ValueError('中文字幕文件不存在。')
        entry['title'] = entry['title'] or Path(entry['video']).name
        return entry

    def _check_manual(self, revision):
        if type(revision) is not int or revision != self.manual_revision:
            raise ValueError('手动列表已变更，请重新选择要操作的素材。')

    def update_manual(self, payload):
        action = payload.get('action')
        failures = []
        if action in ('add', 'update'):
            entry = self._validate_manual_entry(payload.get('entry') or {})
        with self.lock:
            # Indices are valid only within the snapshot the user edited. Persist
            # the replacement before publishing its revision to other windows.
            updated = list(self.manual)
            if action in ('update', 'remove'):
                self._check_manual(payload.get('manual_revision'))
            if action == 'add':
                if entry not in updated:
                    updated.append(entry)
            elif action == 'update':
                index = int(payload.get('index', -1))
                if not 0 <= index < len(updated):
                    raise ValueError('请先选择要更新的手动条目。')
                updated[index] = entry
            elif action == 'remove':
                indices = sorted({int(i) for i in (payload.get('indices') or [])}, reverse=True)
                for idx in indices:
                    if not 0 <= idx < len(updated):
                        raise ValueError('请先选择要移除的手动条目。')
                    updated.pop(idx)
            elif action == 'import_reports':
                paths = [clean_path_str(p) for p in (payload.get('paths') or []) if clean_path_str(p)]
                for path in paths:
                    try:
                        for item in report_items(path):
                            if item['ready'] and item['entry'] not in updated:
                                updated.append(item['entry'])
                            elif not item['ready']:
                                failures.append(f"{item['entry']['title']}：{item['status']}")
                    except Exception as error:
                        failures.append(str(error))
            else:
                raise ValueError('未知的手动列表操作。')
            if updated != self.manual:
                write_json(BASE / 'advanced_queue.json', updated)
                self.manual = updated
                self.manual_revision += 1
            state = self.get_state()
        state['warnings'] = failures
        return state

    def _share_entries(self, payload):
        """Validate the displayed queue while holding the controller lock."""
        if self.server or self.sharing_preparing:
            raise ValueError('请先停止当前投送，再更换列表。')
        if payload.get('source') == 'manual':
            self._check_manual(payload.get('manual_revision'))
            entries = self.manual
        else:
            self._check_library(payload.get('library_revision'))
            if payload.get('checked') != sorted(self.checked):
                raise ValueError('勾选的素材已变更，请确认后重新投送。')
            entries = [item['entry'] for item in self.library_items if item['id'] in self.checked and item['ready']]
        if not entries:
            raise ValueError('请先勾选素材，或在高级页面添加手动列表。')
        return entries

    def start_sharing(self, payload):
        requested = payload['settings'] if isinstance(payload.get('settings'), dict) else {}
        with self.lock:
            self._share_entries(payload)
            initial = dict(self.settings)
            initial_address = self.selected_address
            revision = self.share_revision

        # Probing may take seconds and writes the detected FFmpeg/Python paths.
        # Keep those writes private until the selection has been checked again.
        detected = dict(initial)
        diagnose_for_action('share', detected)

        with self.lock:
            entries = [dict(item) for item in self._share_entries(payload)]
            # Parallel startup checks may already have resolved the same paths.
            if (revision != self.share_revision or self.settings not in (initial, detected)
                    or initial_address != self.selected_address):
                raise ValueError('投送设置或任务已变更，请确认后重新投送。')
            address = str(requested.get('address', self.selected_address)).strip()
            if not address:
                raise ValueError('没有可用网络，请连接 Wi-Fi 并在“高级”中刷新网络。')
            name = str(requested.get('device_name', self.settings.get('device_name') or '')).strip() or 'Miraa助手'
            if len(name.encode('utf-8')) > 36:
                raise ValueError('设备名称请不超过 12 个汉字。')

            self._apply_settings(requested)
            for key in ('ffmpeg', 'python'):
                if key in detected:
                    self.settings[key] = detected[key]
            self.last_dep_error = None
            self.transfer_log = BASE / 'logs' / (now().strftime('transfer_%Y%m%d_%H%M%S_%f') + '.jsonl')
            self.share_revision += 1
            self.sharing_preparing = True
            self.share_cancel.clear()
            self.share_status = '正在检查文件并准备投送…'
            self.share_name = name
            ffmpeg_path = self.settings['ffmpeg']

        def receive(value):
            try:
                with self.log_lock, self.transfer_log.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(value, ensure_ascii=False) + '\n')
            except OSError:
                pass
            kind = value.get('event')
            if kind == 'listening':
                self.note(f'已开始投送 {value.get("count", 0)} 项。')
            elif kind == 'delivered' and value.get('all_files_sent'):
                with self.lock:
                    self.share_status = f'{value.get("title", "")}：文件已传出，请在手机确认接收。'
                self.note(f'{value.get("title", "")}：文件已传出。')
            elif kind == 'error':
                self.note('投送异常：' + str(value.get('message', '')))

        def work():
            server = None
            try:
                materials = []
                for entry in entries:
                    if self.share_cancel.is_set():
                        break
                    materials.append(Material(entry, ffmpeg_path, BASE / 'cache/transfer'))
                if self.share_cancel.is_set():
                    with self.lock:
                        self.sharing_preparing = False
                        self.share_status = '已停止投送。'
                    return
                server = DropServer(materials, address, name=name, on_event=receive).start()
                stop_immediately = False
                with self.lock:
                    if self.share_cancel.is_set() or self.closing:
                        self.share_status = '正在停止投送…'
                        stop_immediately = True
                    else:
                        self.sharing_preparing = False
                        self.server = server
                        self.share_status = f'投送中。手机打开“＋ → Miraa 投送 → {server.name}”，选择素材下载。'
                if stop_immediately:
                    server.stop()
                    with self.lock:
                        self.sharing_preparing = False
                        self.share_status = '已停止投送。'
                    return
            except Exception as error:
                if server:
                    server.stop()
                dep_err = classify_runtime_error(error, detected, mode=None)
                with self.lock:
                    self.sharing_preparing = False
                    self.server = None
                    if dep_err:
                        self.last_dep_error = {
                            'component': dep_err.component,
                            'title': dep_err.title,
                            'message': dep_err.message,
                        }
                        self.share_status = dep_err.message
                    else:
                        self.share_status = '无法开始投送：' + str(error)
                self.note('无法开始投送：' + str(error))

        threading.Thread(target=work, daemon=True).start()
        return self.get_state()

    def stop_sharing(self, revision=None):
        with self.lock:
            if revision is not None and revision != self.share_revision:
                raise ValueError('投送任务已变更，请确认当前任务后再停止。')
            self.share_cancel.set()
            server = self.server
            self.server = None
            if not server:
                if self.sharing_preparing:
                    self.share_status = '正在取消投送准备…'
                return self.get_state()
            self.sharing_preparing = True
            self.share_status = '正在停止投送…'

        def work():
            try:
                server.stop()
            finally:
                with self.lock:
                    self.sharing_preparing = False
                    self.share_status = '已停止投送。'

        threading.Thread(target=work, daemon=True).start()
        return self.get_state()

    def open_dialog(self, kind, filter_kind='all'):
        with self.dialog_lock:
            types = {
                'video': VIDEO_TYPES,
                'subtitle': SUBTITLE_TYPES,
                'json': JSON_TYPES,
                'srt': SRT_TYPES,
                'report': REPORT_TYPES,
                'ffmpeg': FFMPEG_TYPES,
                'pth': PTH_TYPES,
            }.get(filter_kind, [('所有文件', '*.*')])
            try:
                import tkinter as tk
                from tkinter import filedialog
                try:
                    ctypes.windll.shcore.SetProcessDpiAwareness(1)
                except (AttributeError, OSError):
                    pass
                root = tk.Tk()
                root.withdraw()
                try:
                    root.attributes('-topmost', True)
                except tk.TclError:
                    pass
                try:
                    if kind == 'folder':
                        value = filedialog.askdirectory(parent=root, title='选择目录')
                        return {'path': value or ''}
                    if kind == 'files':
                        values = filedialog.askopenfilenames(parent=root, title='选择文件（可多选）', filetypes=types)
                        return {'paths': list(values)}
                    value = filedialog.askopenfilename(parent=root, title='选择文件', filetypes=types)
                    return {'path': value or ''}
                finally:
                    root.destroy()
            except ImportError:
                return self._open_dialog_powershell(kind, types)

    def _open_dialog_powershell(self, kind, types):
        if os.name != 'nt':
            raise ValueError('当前环境不支持原生文件选择弹窗，请直接粘贴路径或拖入文件。')
        ps_exe = str(Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe')
        if kind == 'folder':
            script = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "Add-Type -AssemblyName System.Windows.Forms\n"
                "[System.Windows.Forms.Application]::EnableVisualStyles()\n"
                "$owner = New-Object System.Windows.Forms.Form\n"
                "$owner.TopMost = $true; $owner.ShowInTaskbar = $false\n"
                "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog\n"
                "$dlg.Description = '选择目录'\n"
                "$dlg.UseDescriptionForTitle = $true\n"
                "$res = $dlg.ShowDialog($owner)\n"
                "$owner.Dispose()\n"
                "$val = if ($res -eq [System.Windows.Forms.DialogResult]::OK) { $dlg.SelectedPath } else { '' }\n"
                "@{ path = $val } | ConvertTo-Json -Compress\n"
            )
        else:
            filter_parts = []
            for label, pat in types:
                win_pat = ';'.join(pat.split())
                filter_parts.append(f'{label} ({win_pat})|{win_pat}')
            filter_str = '|'.join(filter_parts).replace("'", "''")
            multi = '$true' if kind == 'files' else '$false'
            out_assign = (
                "$out = if ($res -eq [System.Windows.Forms.DialogResult]::OK) { @{ paths = @($dlg.FileNames) } } else { @{ paths = @() } }"
                if kind == 'files'
                else "$out = if ($res -eq [System.Windows.Forms.DialogResult]::OK) { @{ path = $dlg.FileName } } else { @{ path = '' } }"
            )
            script = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
                "Add-Type -AssemblyName System.Windows.Forms\n"
                "[System.Windows.Forms.Application]::EnableVisualStyles()\n"
                "$owner = New-Object System.Windows.Forms.Form\n"
                "$owner.TopMost = $true; $owner.ShowInTaskbar = $false\n"
                "$dlg = New-Object System.Windows.Forms.OpenFileDialog\n"
                f"$dlg.Filter = '{filter_str}'\n"
                f"$dlg.Multiselect = {multi}\n"
                "$res = $dlg.ShowDialog($owner)\n"
                "$owner.Dispose()\n"
                f"{out_assign}\n"
                "$out | ConvertTo-Json -Compress\n"
            )
        encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
        proc = subprocess.run(
            [ps_exe, '-NoProfile', '-STA', '-EncodedCommand', encoded],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if proc.returncode != 0:
            raise ValueError('打开系统文件选择框失败：' + (proc.stderr or '').strip()[:200])
        out = (proc.stdout or '').strip()
        return json.loads(out) if out else ({'paths': []} if kind == 'files' else {'path': ''})

    def prepare_upload_target(self, filename):
        target_dir = BASE / 'cache' / 'webui_inputs' / uuid.uuid4().hex[:10]
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir / sanitize_filename(filename)

    def save_uploaded_file(self, filename, raw_bytes):
        if len(raw_bytes) > UPLOAD_MAX_BYTES:
            raise ValueError('单次 JSON 上传限制 64 MB，请改用流式上传。')
        target = self.prepare_upload_target(filename)
        target.write_bytes(raw_bytes)
        return {'path': str(target)}

    def shutdown(self):
        with self.lock:
            self.closing = True
            proc = self.process
        self.installer.cancel()
        self.cancel_processing()
        self.stop_sharing()

        def cleanup_and_exit():
            if proc and proc.poll() is None:
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            deadline = time.monotonic() + 2.0
            while self.installer.get_state().get('active') and time.monotonic() < deadline:
                time.sleep(0.05)
            if self.on_shutdown:
                self.on_shutdown()

        threading.Thread(target=cleanup_and_exit, daemon=True).start()
        return {'ok': True}

    def review_folder(self, item_id):
        # Never accept a file path from the client.
        with self.lock:
            for job in self.jobs:
                if job['id'] == item_id and job['status'] == '完成':
                    return job['output']
            for item in self.library_items:
                if item['id'] == item_id and item.get('reviewable'):
                    return item['directory']
        raise ValueError('找不到已完成的素材，请刷新列表。')

    def _media_url(self, item_id, source, path):
        # The browser cannot attach our API header to media requests. Give it only
        # a random capability for this one source in the current local session.
        ticket = secrets.token_urlsafe(32)
        identity = _file_identity(path.stat())
        with self.lock:
            self.media_tickets[ticket] = (item_id, source, path, identity)
            if len(self.media_tickets) > 512:
                self.media_tickets.popitem(last=False)
        return '/api/review/media?ticket=' + ticket

    def resolve_media(self, ticket):
        with self.lock:
            item_id, source, path, identity = self.media_tickets[ticket]
            self.media_tickets.move_to_end(ticket)
        # Recheck completion and the manifest even for a previously issued ticket.
        review = Review(self.review_folder(item_id), audio_only=True)
        settings = self._get_settings_snapshot()
        if source == 'fallback':
            # Validate seeks against the same duration as view() for older manifests.
            review.probe_duration(settings)
        current = review.vocals_file(settings) if source == 'vocals' else review.video
        if current != path:
            raise ValueError('素材已变化，请重新打开。')
        return review, settings, source, path, identity

    def handle_api(self, method, path, query, payload):
        if method == 'POST' and path == '/api/update/check':
            return 200, self.check_updates()
        if method == 'POST' and path == '/api/update/install':
            return 200, self.install_update(payload.get('version'))
        if method == 'POST' and path == '/api/update/preference':
            enabled = payload.get('enabled')
            if not isinstance(enabled, bool):
                raise ValueError('请选择是否自动检查更新。')
            with self.lock:
                save_settings({**self.settings, 'check_updates': enabled})
                self.settings['check_updates'] = enabled
            return 200, self.get_state()
        if method == 'GET' and path == '/api/review':
            item_id = query['id'][0]
            review = Review(self.review_folder(item_id))
            settings = self._get_settings_snapshot()
            result = review.view(settings)
            result.update(media_kind=review.media_kind,
                          media_url=self._media_url(item_id, 'original', review.video),
                          fallback_url=self._media_url(item_id, 'fallback', review.video))
            vocals = review.vocals_file(settings)
            if vocals:
                result['vocals_url'] = self._media_url(item_id, 'vocals', vocals)
            return 200, result
        if method == 'POST' and path == '/api/review/save':
            with self.lock:
                if self.server or self.sharing_preparing:
                    raise ValueError('请先停止投送再保存校对，避免手机收到不同版本的文件。')
                folder = self.review_folder(payload.get('id'))
                result = Review(folder).save(self.settings, payload)
            self.refresh_library()
            return 200, result
        if method == 'GET' and path == '/api/state':
            return 200, self.get_state()
        if method == 'POST' and path == '/api/jobs/add':
            return 200, self.add_job(payload)
        if method == 'POST' and path == '/api/jobs/remove':
            return 200, self.remove_jobs(payload.get('ids'))
        if method == 'POST' and path == '/api/processing/start':
            return 200, self.start_processing(payload)
        if method == 'POST' and path == '/api/processing/cancel':
            return 200, self.cancel_processing()
        if method == 'POST' and path == '/api/library/root':
            return 200, self.refresh_library(payload.get('root', ''))
        if method == 'POST' and path == '/api/library/refresh':
            return 200, self.refresh_library()
        if method == 'POST' and path == '/api/library/check':
            return 200, self.update_checked(payload.get('action'), payload.get('id'), payload.get('library_revision'))
        if method == 'POST' and path == '/api/open-folder':
            return 200, self.open_folder(payload.get('path'))
        if method == 'POST' and path == '/api/network/refresh':
            self.refresh_network(preferred=payload.get('address'))
            return 200, self.get_state()
        if method == 'POST' and path == '/api/settings/save':
            self._apply_settings(payload, persist=True)
            self.note('设置已保存。')
            return 200, self.get_state()
        if method == 'POST' and path == '/api/manual/update':
            return 200, self.update_manual(payload)
        if method == 'POST' and path == '/api/share/start':
            return 200, self.start_sharing(payload)
        if method == 'POST' and path == '/api/share/stop':
            revision = payload.get('share_revision')
            if type(revision) is not int:
                raise ValueError('请刷新页面后再停止投送。')
            return 200, self.stop_sharing(revision)
        if method == 'POST' and path == '/api/dialog/file':
            return 200, self.open_dialog('file', payload.get('filter', 'all'))
        if method == 'POST' and path == '/api/dialog/files':
            return 200, self.open_dialog('files', payload.get('filter', 'all'))
        if method == 'POST' and path == '/api/dialog/folder':
            return 200, self.open_dialog('folder')
        if method == 'POST' and path == '/api/upload':
            raw = base64.b64decode(payload.get('data', ''), validate=True)
            return 200, self.save_uploaded_file(payload.get('filename', 'subtitle.srt'), raw)
        if method == 'GET' and path == '/api/init/status':
            force_probe = (query.get('refresh') or [''])[0] == '1'
            return 200, self.refresh_init_status(force_probe=force_probe)
        if method == 'POST' and path == '/api/init/complete':
            with self.lock:
                self.settings['initialized'] = True
                if 'mirror_profile' in payload:
                    self.settings['mirror_profile'] = str(payload['mirror_profile']).strip() or 'auto_cn'
                save_settings(self.settings)
            return 200, self.refresh_init_status()
        if method == 'POST' and path == '/api/init/ffmpeg-test':
            with self.lock:
                res = configure_ffmpeg(payload.get('path', ''), self.settings)
            status = self.refresh_init_status()
            return 200, {'test_result': res, 'init_status': status}
        if method == 'POST' and path == '/api/init/import-model':
            res = import_local_model(payload.get('component', ''), payload.get('path', ''), self.settings)
            status = self.refresh_init_status()
            return 200, {'import_result': res, 'init_status': status}
        if method == 'POST' and path == '/api/init/install':
            mirror = payload.get('mirror_profile') or self.settings.get('mirror_profile', 'auto_cn')
            with self.lock:
                if self.processing:
                    raise ValueError('请等待字幕处理完成。')
                self.settings['mirror_profile'] = mirror
                save_settings(self.settings)
                inst = self.installer.start(
                    payload.get('target', 'all_missing'),
                    mirror_profile=mirror,
                    force=bool(payload.get('force', False)),
                )
            return 200, {'installer': inst, 'init_status': self.refresh_init_status()}
        if method == 'POST' and path == '/api/init/cancel':
            self.installer.cancel()
            return 200, {'installer': self.installer.get_state()}
        if method == 'POST' and path == '/api/shutdown':
            return 200, self.shutdown()
        return 404, {'error': 'Not found'}


def _file_identity(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _byte_range(value, size):
    """Return [start, stop) for a single HTTP byte range."""
    match = re.fullmatch(r'bytes=([0-9]*)-([0-9]*)', value.strip(), re.I)
    if not match:
        raise ValueError
    first, last = match.groups()
    if first:
        start = int(first)
        stop = min(size, int(last) + 1) if last else size
    else:
        start, stop = max(size - int(last), 0), size
    if start >= stop:
        raise ValueError
    return start, stop


def _is_valid_loopback_host(host_header, expected_port):
    if not host_header:
        return False
    try:
        parsed = urlsplit('//' + host_header.strip())
        name = (parsed.hostname or '').lower()
        port = parsed.port
    except ValueError:
        return False
    return name in ('127.0.0.1', 'localhost', '::1') and port in (None, expected_port)


def _is_valid_local_origin(url_value, expected_port):
    if not url_value:
        return False
    try:
        parsed = urlsplit(url_value.strip())
        name = (parsed.hostname or '').lower()
        port = parsed.port
    except ValueError:
        return False
    return parsed.scheme == 'http' and name in ('127.0.0.1', 'localhost', '::1') and port == expected_port


def create_server(controller, host='127.0.0.1', port=DEFAULT_PORT, *, strict_port=False):
    html_path = BASE / 'web' / 'index.html'
    api_token = secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def handle(self):
            # A player may discard its keep-alive connection between range requests.
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                self.close_connection = True

        def log_message(self, *args):
            pass

        def send_json(self, status, data):
            body = json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            if controller.closing:
                self.send_header('Connection', 'close')
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)

        def send_html(self, status, text):
            body = text.encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.end_headers()
            self.wfile.write(body)

        def _check_origin_and_host(self, require_token=False, require_json=False):
            port_now = self.server.server_port
            if not _is_valid_loopback_host(self.headers.get('Host', ''), port_now):
                self.send_json(403, {'error': '拒绝非本机 Host 请求'})
                return False
            origin = self.headers.get('Origin')
            if origin is not None and not _is_valid_local_origin(origin, port_now):
                self.send_json(403, {'error': '拒绝跨源请求 (Origin)'})
                return False
            referer = self.headers.get('Referer')
            if origin is None and referer is not None and not _is_valid_local_origin(referer, port_now):
                self.send_json(403, {'error': '拒绝跨源请求 (Referer)'})
                return False
            if require_token:
                sent_token = self.headers.get('X-Miraa-Token', '')
                if not hmac.compare_digest(sent_token, api_token):
                    self.send_json(403, {'error': '缺少或无效的本地会话令牌，请刷新页面后重试'})
                    return False
            if require_json:
                ctype = (self.headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()
                if ctype != 'application/json':
                    self.send_json(415, {'error': '仅接受 application/json 请求'})
                    return False
            return True

        def _media_headers(self, status, mime, *, length=None, content_range=None):
            self.send_response(status)
            self.send_header('Content-Type', mime)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
            if length is None:
                # A live transcode has no byte offsets. Seeking starts another stream.
                self.send_header('Accept-Ranges', 'none')
                self.send_header('Connection', 'close')
                self.close_connection = True
            else:
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Length', str(length))
            if content_range:
                self.send_header('Content-Range', content_range)
            self.end_headers()

        def _serve_file(self, stream, mime, size):
            ranges = self.headers.get_all('Range')
            start, stop, content_range = 0, size, None
            if ranges:
                try:
                    start, stop = _byte_range(','.join(ranges), size)
                except ValueError:
                    return self._media_headers(416, mime, length=0, content_range=f'bytes */{size}')
                content_range = f'bytes {start}-{stop - 1}/{size}'
            self._media_headers(206 if ranges else 200, mime, length=stop-start, content_range=content_range)
            if self.command == 'HEAD':
                return
            stream.seek(start)
            remaining = stop - start
            while remaining:
                chunk = stream.read(min(256 * 1024, remaining))
                if not chunk:
                    self.close_connection = True
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

        def _serve_transcode(self, review, settings, start):
            mime = 'video/webm' if review.media_kind == 'video' else 'audio/mpeg'
            if self.command == 'HEAD':
                return self._media_headers(200, mime)
            with closing(review.transcode(settings, start)) as chunks:
                try:
                    first = next(chunks)
                except (OSError, StopIteration, KeyError):
                    return self.send_json(422, {'error': '无法转码此媒体，请检查文件和 FFmpeg。'})
                self._media_headers(200, mime)
                self.wfile.write(first)
                for chunk in chunks:
                    self.wfile.write(chunk)

        def _serve_media(self, query):
            # A local alias or a different loopback port is still a different origin.
            host = self.headers['Host'].lower()
            try:
                if self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none'):
                    raise ValueError
                for header in ('Origin', 'Referer'):
                    value = self.headers.get(header)
                    if value and urlsplit(value).netloc.lower() != host:
                        raise ValueError
                params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
                ticket, = params.pop('ticket')
                review, settings, source, path, identity = controller.resolve_media(ticket)
                if params and (source != 'fallback' or set(params) != {'start'}):
                    raise ValueError
                stream = path.open('rb')
            except (KeyError, ValueError, OSError, TypeError, AttributeError):
                return self.send_json(403, {'error': '无效的媒体链接，请重新打开素材。'})
            try:
                with stream:
                    stat = os.fstat(stream.fileno())
                    if identity != _file_identity(stat):
                        return self.send_json(403, {'error': '素材已变化，请重新打开。'})
                    if source != 'fallback':
                        return self._serve_file(stream, MEDIA_TYPES[path.suffix.lower()], stat.st_size)
                try:
                    start = float(params.get('start', ['0'])[0])
                    if not math.isfinite(start) or start < 0 or (review.duration and start >= review.duration):
                        raise ValueError
                except (ValueError, TypeError):
                    return self.send_json(400, {'error': '无效的播放位置。'})
                self._serve_transcode(review, settings, start)
            except OSError:
                # Seeking and switching sources routinely abort an active response.
                self.close_connection = True

        def do_HEAD(self):
            if not self._check_origin_and_host():
                return
            parsed = urlsplit(self.path)
            if parsed.path == '/api/review/media':
                return self._serve_media(parsed.query)
            return self.send_json(404, {'error': 'Not found'})

        def do_GET(self):
            if not self._check_origin_and_host(require_token=False):
                return
            parsed = urlsplit(self.path)
            if parsed.path == '/api/review/media':
                return self._serve_media(parsed.query)
            if parsed.path in ('/', '/index.html'):
                if not html_path.is_file():
                    return self.send_json(500, {'error': '缺少前端页面文件 web/index.html'})
                html_text = html_path.read_text(encoding='utf-8')
                html_text = html_text.replace(
                    '<meta name="miraa-token" content="">',
                    f'<meta name="miraa-token" content="{api_token}">',
                    1,
                )
                return self.send_html(200, html_text)
            if parsed.path in ('/icon.png', '/favicon.ico'):
                icon_path = BASE / 'web' / 'icon.png'
                if not icon_path.is_file():
                    return self.send_json(404, {'error': 'Icon not found'})
                body = icon_path.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'image/png')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path in ('/review.js', '/review.css'):
                body = (BASE / 'web' / parsed.path[1:]).read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'text/javascript; charset=utf-8' if parsed.path.endswith('.js') else 'text/css; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path.startswith('/api/'):
                need_token = parsed.path != '/api/state'
                if need_token and not hmac.compare_digest(self.headers.get('X-Miraa-Token', ''), api_token):
                    return self.send_json(403, {'error': '缺少或无效的本地会话令牌，请刷新页面后重试'})
                if parsed.path == '/api/review/audio':
                    try:
                        query = parse_qs(parsed.query)
                        folder = controller.review_folder(query['id'][0])
                        body = Review(folder, audio_only=True).audio(
                            controller._get_settings_snapshot(), float(query['start'][0]),
                            float(query['end'][0]), original=query.get('original') == ['1'])
                    except Exception as error:
                        return self.send_json(400, {'error': str(error)})
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/octet-stream')
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return
                try:
                    status, result = controller.handle_api('GET', parsed.path, parse_qs(parsed.query), {})
                    return self.send_json(status, result)
                except Exception as error:
                    return self.send_json(400, {'error': str(error)})
            return self.send_json(404, {'error': 'Not found'})

        def do_POST(self):
            parsed = urlsplit(self.path)
            is_upload_stream = parsed.path == '/api/upload-stream'
            if not self._check_origin_and_host(require_token=True, require_json=not is_upload_stream):
                return
            # Serialize the start of an update against writes, including streaming uploads.
            if parsed.path == '/api/update/install':
                return self._post(parsed, is_upload_stream)
            with controller.lock:
                if controller.closing or controller.update['phase'] == 'installing':
                    self.close_connection = True
                    return self.send_json(409, {'error': '助手正在更新或退出，请稍候。'})
                controller.active_writes += 1
            try:
                return self._post(parsed, is_upload_stream)
            finally:
                with controller.lock:
                    controller.active_writes -= 1

        def _post(self, parsed, is_upload_stream):
            if is_upload_stream:
                target = None
                try:
                    length_hdr = self.headers.get('Content-Length')
                    if length_hdr is None:
                        return self.send_json(411, {'error': '缺少 Content-Length 请求头'})
                    length = int(length_hdr)
                    if length < 0 or length > STREAM_UPLOAD_MAX_BYTES:
                        return self.send_json(413, {'error': '文件体积超出流式接收限制'})
                    query = parse_qs(parsed.query)
                    filename = query.get('name', [''])[0] or unquote(self.headers.get('X-File-Name', '')) or 'uploaded_file'
                    target = controller.prepare_upload_target(filename)
                    remaining = length
                    with target.open('wb') as stream:
                        while remaining > 0:
                            chunk = self.rfile.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ValueError('上传连接已中断，文件未完整写入。')
                            stream.write(chunk)
                            remaining -= len(chunk)
                    return self.send_json(200, {'path': str(target)})
                except ValueError as error:
                    if target:
                        shutil.rmtree(target.parent, ignore_errors=True)
                    return self.send_json(400, {'error': str(error)})
                except Exception as error:
                    if target:
                        shutil.rmtree(target.parent, ignore_errors=True)
                    return self.send_json(500, {'error': str(error)})
            try:
                length = int(self.headers.get('Content-Length', '0') or '0')
                if length > UPLOAD_MAX_BYTES * 2:
                    return self.send_json(413, {'error': '请求体过大'})
                raw = self.rfile.read(length) if length > 0 else b'{}'
                payload = json.loads(raw.decode('utf-8')) if raw else {}
                status, result = controller.handle_api('POST', parsed.path, parse_qs(parsed.query), payload)
                return self.send_json(status, result)
            except DependencyError as error:
                return self.send_json(400, {
                    'error': str(error),
                    'missing_dependency': {
                        'component': error.component,
                        'title': error.title,
                        'message': error.message,
                    },
                })
            except ValueError as error:
                return self.send_json(400, {'error': str(error)})
            except Exception as error:
                return self.send_json(500, {'error': str(error)})

    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError:
        if strict_port:
            raise
        server = ThreadingHTTPServer((host, 0), Handler)
    server.daemon_threads = True
    server.api_token = api_token
    return server


def existing_webui_url():
    url_file = BASE / 'logs' / 'webui_url.txt'
    if not url_file.is_file():
        return None
    url = url_file.read_text(encoding='utf-8', errors='ignore').strip()
    if not url.startswith('http://127.0.0.1:'):
        return None
    try:
        with urllib.request.urlopen(url.rstrip('/') + '/api/state', timeout=1.2) as resp:
            if resp.status == 200:
                return url
    except Exception:
        return None
    return None


def open_browser(url):
    os.environ.pop('BROWSER', None)
    if os.name == 'nt':
        try:
            subprocess.Popen(
                ['cmd.exe', '/c', 'start', '', url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            return
        except OSError:
            pass
    webbrowser.open(url)


def main():
    no_browser = '--no-browser' in sys.argv
    restart_port = int(os.environ.pop('MIRAA_RESTART_PORT', 0))
    result = os.environ.pop('MIRAA_UPDATE_RESULT', None)
    active_url = None if restart_port else existing_webui_url()
    if active_url:
        if sys.stdout is not None:
            print(f'Miraa助手已在运行：{active_url}', flush=True)
        if not no_browser:
            open_browser(active_url)
        return

    server_ref = {'server': None}
    stop_event = threading.Event()

    def trigger_shutdown():
        time.sleep(0.15)
        stop_event.set()
        if server_ref['server']:
            server_ref['server'].shutdown()

    controller = WebController(on_shutdown=trigger_shutdown, update_result=result)
    server = create_server(controller, port=restart_port or DEFAULT_PORT, strict_port=bool(restart_port))
    server_ref['server'] = server
    url = f'http://127.0.0.1:{server.server_port}'
    url_file = BASE / 'logs' / 'webui_url.txt'
    url_file.write_text(url, encoding='utf-8')

    if sys.stdout is not None:
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        print(f'Miraa助手 WebUI 已启动：{url}', flush=True)
        print('如需退出，可在网页左下角点击“退出助手”或直接关闭此窗口。', flush=True)

    if not no_browser:
        threading.Timer(0.35, lambda: open_browser(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        controller.shutdown()
    finally:
        server.server_close()
        try:
            if url_file.is_file() and url_file.read_text(encoding='utf-8', errors='ignore').strip() == url:
                url_file.unlink()
        except OSError:
            pass

    if controller.pending_update:
        app_update.install(BASE, server.server_port, *controller.pending_update)


if __name__ == '__main__':
    main()
