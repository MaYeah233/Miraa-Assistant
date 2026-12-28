"""Discover result directories and legacy reports; skip incomplete packages."""
from pathlib import Path
import hashlib
import os
from workflow import read_json


def resolved(value, folder):
    if not value: return ''
    path = Path(value)
    return str((path if path.is_absolute() else folder / path).resolve())


def library_item(data, folder, source):
    entry = {'title': data.get('title') or Path(data.get('video') or data.get('media') or folder.name).name,
             'video': resolved(data.get('video') or data.get('media'), folder),
             'japanese': resolved(data.get('japanese') or data.get('json'), folder),
             'chinese': resolved(data.get('chinese') or data.get('chinese_srt') or data.get('phone_second_srt'), folder),
             'sync_chinese': data.get('sync_chinese', True)}
    if data.get('video_sha256'):
        entry['video_sha256'] = data['video_sha256']
    state = data.get('status', 'complete')
    missing = [label for key, label in (('video', '视频'), ('japanese', '逐词字幕'), ('chinese', '中文'))
               if (key != 'chinese' or entry[key]) and (not entry[key] or not Path(entry[key]).is_file())]
    ready = state == 'complete' and not missing
    status = '可投送' if ready else '缺少' + '、'.join(missing) if state == 'complete' else {'processing': '处理中', 'failed': '处理失败', 'cancelled': '已停止'}.get(state, '未完成')
    # One report may reuse a subtitle across different media or translations.
    paths = (entry['video'], entry['japanese'], entry['chinese'])
    identity = paths if ready else (str(source.resolve()), *paths)
    key = hashlib.sha256('\0'.join(identity).encode()).hexdigest()[:24]
    reviewable = ready and source.name == 'material.json' and data.get('japanese') == '日语逐词.json'
    flagged = {flag.get('line') for flag in data.get('review_flags', []) if isinstance(flag, dict)}
    return {'id': key, 'entry': entry, 'directory': str(folder), 'source': str(source),
            'reviewable': reviewable, 'pending_review': len(flagged.difference(data.get('reviewed_lines', []))),
            'created': data.get('created_at') or folder.name, 'ready': ready, 'status': status, 'error': data.get('error', '')}


def report_items(path):
    path = Path(path)
    data = read_json(path)
    return [library_item(job, path.parent, path) for job in data.get('jobs', [])]


def scan_library(root):
    root = Path(root).resolve()
    if not root.is_dir(): return [], [f'目录不存在：{root}']
    found, errors = [], []
    native_folders = set()
    reports = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        folder = Path(directory)
        dirs[:] = [name for name in dirs if name not in ('cache', 'logs', '.git', '__pycache__', 'models', '.venv')
                   and not name.startswith(('.review-', '.rollback-')) and not (folder / name).is_symlink()]
        if len(folder.relative_to(root).parts) >= 5: dirs[:] = []
        if 'material.json' in files:
            native_folders.add(folder)
            path = folder / 'material.json'
            try:
                found.append(library_item(read_json(path), folder, path))
            except Exception as error:
                errors.append(f'{folder.name}：{error}')
        if '处理报告.json' in files: reports.append(folder / '处理报告.json')
    for path in reports:
        if path.parent in native_folders: continue
        try:
            found.extend(report_items(path))
        except Exception as error:
            errors.append(f'{path.parent.name}：{error}')
    unique = {}
    for item in found:
        unique.setdefault(item['id'], item)
    return sorted(unique.values(), key=lambda item: item['created'], reverse=True), errors
