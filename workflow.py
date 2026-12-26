"""Input preparation and portable per-video output packages. No Hive is needed."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
import html
import json
import re
import shutil
import time
import traceback
import uuid

from engine import VERSION
from engine.core import read_text, read_subtitle_pair, validate_cues, write_cues_srt, make_native, write_srt
from subtitle_sync import parse_srt, synchronize_chinese

BASE = Path(__file__).resolve().parent


def now():
    return datetime.now(timezone(timedelta(hours=8)))


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write_json(path, data):
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def clean_line(text):
    return html.unescape(re.sub(r'<[^>]*>', '', text)).strip()


def single_track(path, prefer='auto'):
    if Path(path).suffix.lower() not in ('.srt', '.lrc'):
        raise ValueError('请选择 LRC 或 SRT 字幕。')
    return read_subtitle_pair(path, lrc_mode='single', prefer=prefer)[0]


def bilingual_tracks(path):
    if Path(path).suffix.lower() == '.lrc':
        jp, cn, _ = read_subtitle_pair(path, lrc_mode='bilingual', prefer='auto')
        return jp, cn
    if Path(path).suffix.lower() != '.srt':
        raise ValueError('双语字幕请选择 LRC 或 SRT。')
    entries = parse_srt(read_text(path, prefer='auto'), label='双语 SRT 字幕')
    rows = [list(filter(None, map(clean_line, cue['text'].splitlines()))) for cue in entries]
    jp, cn = [], []
    def cue(original, text):
        return {'start': original['start'] / 1000, 'end': original['end'] / 1000, 'text': text}
    if all(len(lines) == 2 for lines in rows):
        for item, lines in zip(entries, rows):
            jp.append(cue(item, lines[0]))
            cn.append(cue(item, lines[1]))
    elif all(len(lines) == 1 for lines in rows) and len(entries) % 2 == 0:
        for index in range(0, len(entries), 2):
            a, b = entries[index:index + 2]
            if (a['start'], a['end']) != (b['start'], b['end']):
                raise ValueError('分成两条的双语 SRT 须使用相同时间，原文在前、中文在后；也可使用“日语 / 中文分开”模式。')
            jp.append(cue(a, rows[index][0]))
            cn.append(cue(b, rows[index + 1][0]))
    else:
        raise ValueError('双语 SRT 每条须为日语一行、中文一行，或相同时间的原文 / 中文两条。请整理格式或选择分开模式。')
    validate_cues(jp)
    validate_cues(cn)
    return jp, cn


def input_tracks(job):
    media = Path(job.get('video', ''))
    if not media.is_file(): raise ValueError('请选择存在的视频文件。')
    if job.get('layout', 'bilingual') == 'bilingual':
        subtitle = Path(job.get('subtitle', ''))
        if not subtitle.is_file(): raise ValueError('请选择双语字幕。')
        jp, cn = bilingual_tracks(subtitle)
    elif job['layout'] == 'separate':
        subtitle = Path(job.get('japanese', ''))
        if not subtitle.is_file(): raise ValueError('请选择日语字幕。')
        jp = single_track(subtitle, prefer='japanese')
        chinese = job.get('chinese', '')
        if chinese and not Path(chinese).is_file(): raise ValueError('中文字幕文件不存在。')
        cn = single_track(chinese, prefer='chinese') if chinese else []
    else:
        raise ValueError('未知的字幕模式。')
    if cn and len(jp) != len(cn):
        raise ValueError(f'日语 {len(jp)} 句、中文 {len(cn)} 句。请先整理成逐句对应，避免中文合并或缺行。')
    return jp, cn


def output_directory(root, video, stamp=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', Path(video).stem).strip(' .')[:80] or 'video'
    token = (stamp or now()).strftime('%Y%m%d_%H%M%S_%f')[:-3]
    for serial in range(10000):
        folder = root / (stem + '_' + token + (f'_{serial + 1:02d}' if serial else ''))
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise ValueError('无法创建新的结果文件夹。')


def run_jobs(jobs, settings, output_root, cancel_file, emit, engine_factory=None):
    from engine.alignment import Engine, Cancelled, digest_file
    engine_factory = engine_factory or Engine
    actual_settings = dict(settings)
    engine = None
    results = []
    for index, job in enumerate(jobs, 1):
        if Path(cancel_file).exists(): break
        job_id = job.get('id') or uuid.uuid4().hex
        folder = output_directory(output_root, job['video'])
        row = {'id': job_id, 'title': Path(job['video']).name, 'created_at': now().isoformat(timespec='seconds'),
               'status': 'processing', 'tool_version': VERSION, 'directory': str(folder),
               'source_video': str(Path(job['video']).resolve()), 'input': job}
        write_json(folder / 'material.json', row)
        try:
            emit('started', job=job_id, message=f'准备第 {index}/{len(jobs)} 项：{row["title"]}', output=str(folder))
            jp, cn = input_tracks(job)
            source_paths = [Path(job['video'])] + [Path(job[k]) for k in ('subtitle', 'japanese', 'chinese') if job.get(k)]
            source_stats = {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in source_paths}
            primary = folder / '日语_原始.srt'
            write_cues_srt(jp, primary)
            if cn: write_cues_srt(cn, folder / '中文_原始.srt')
            emit('progress', job=job_id, message=f'已保存 {len(jp)} 句日语' + (f'和 {len(cn)} 句中文' if cn else ''))
            if engine is None: engine = engine_factory(actual_settings, cancel_file)
            engine.check()
            media_hash = digest_file(job['video'])
            mode = job.get('mode') or settings.get('mode', 'song')
            audio_start = time.perf_counter()
            audio = engine.audio(job['video'], mode, media_hash, job_id)
            audio_time = time.perf_counter() - audio_start
            # The archive SRT contains decoded text. Parsing it again strips literal <...>.
            validate_cues(jp, len(audio) / 16000)
            original_text = [cue['text'] for cue in jp]
            align_start = time.perf_counter()
            segments = engine.align(audio, jp, job_id)
            inference = {**(getattr(engine, 'device_report', None) or {}),
                         'requested': settings.get('device', 'cpu'),
                         'audio_seconds': round(audio_time, 3),
                         'alignment_seconds': round(time.perf_counter() - align_start, 3)}
            row['inference'] = inference
            if [s['text'] for s in segments] != original_text:
                raise ValueError('对齐结果与输入日语原文不符，已停止导出。')
            native = make_native(segments, {'inference': inference, 'source_text_preserved': True, 'mode': mode, 'audio_sha256': media_hash,
                'alignment_subtitle_sha256': digest_file(primary), 'machine_estimated_timing': True,
                'method': 'htdemucs vocals + sentence-bounded stable-ts medium' if mode == 'song' else 'sentence-bounded stable-ts medium'})
            native_path = folder / '日语逐词.json'
            write_json(native_path, native)
            write_srt(native, folder / '日语.srt')
            if cn:
                corrected, _ = synchronize_chinese((folder / '中文_原始.srt').read_text(encoding='utf-8'), native['output']['segments'])
                (folder / '中文.srt').write_text(corrected, encoding='utf-8', newline='\n')
            engine.check()
            video = Path(job['video']).resolve()
            upload_cache_root = (BASE / 'cache' / 'webui_inputs').resolve()
            is_temp_upload = video.is_relative_to(upload_cache_root)
            if settings.get('copy_video', True) or is_temp_upload:
                emit('progress', job=job_id, message='保存视频副本与投送结果')
                target = folder / video.name
                shutil.copy2(video, target)
                if digest_file(target) != media_hash: raise ValueError('视频复制校验失败，结果未标记为完成。')
                video_entry = target.name
            else:
                video_entry = str(video)
            for name, stat in source_stats.items():
                p = Path(name)
                if not p.is_file() or (p.stat().st_size, p.stat().st_mtime_ns) != stat:
                    raise ValueError('处理期间原文件发生变化，请重新处理。')
            row.update(status='complete', video=video_entry, japanese='日语逐词.json',
                       chinese='中文.srt' if cn else '', sync_chinese=True, lines=len(jp),
                       fragments=len(native['output']['word_timestamps']), video_sha256=media_hash,
                       duration=len(audio) / 16000, mode=mode, review_flags=native['local_alignment']['review_flags'])
            write_json(folder / 'material.json', row)
            report_job = {'id': job_id, 'status': 'complete', 'inference': inference, 'media': str(folder / video_entry) if not Path(video_entry).is_absolute() else video_entry,
                          'json': str(native_path), 'japanese_srt': str(folder / '日语.srt'),
                          'chinese_srt': str(folder / '中文.srt') if cn else None, 'directory': str(folder)}
            write_json(folder / '处理报告.json', {'tool_version': VERSION, 'status': 'complete', 'jobs': [report_job]})
            emit('complete', job=job_id, output=str(folder), inference=inference, lines=len(jp), fragments=row['fragments'])
        except Cancelled:
            row.update(status='cancelled')
            write_json(folder / 'material.json', row)
            results.append(row)
            emit('cancelled', job=job_id, output=str(folder))
            break
        except Exception as error:
            row.update(status='failed', error=str(error))
            write_json(folder / 'material.json', row)
            (folder / '处理失败.txt').write_text(traceback.format_exc(), encoding='utf-8')
            emit('failed', job=job_id, message=str(error), output=str(folder))
        results.append(row)
    status = 'cancelled' if Path(cancel_file).exists() else 'complete' if len(results) == len(jobs) and all(r['status'] == 'complete' for r in results) else 'partial_failure'
    emit('finished', status=status, output=str(output_root), successes=sum(r['status'] == 'complete' for r in results))
    return results
