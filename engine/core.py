"""Local subtitle parsing, Miraa export, and strict validation (no model imports)."""
from bisect import bisect_right
from pathlib import Path
import copy
import hashlib
import html
import re
import uuid

from engine import VERSION


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _script_score(text):
    kana = len(re.findall(r'[\u3040-\u30ff]', text))
    halfwidth = len(re.findall(r'[\uff61-\uff9f]', text))
    rare_cjk = len(re.findall(r'[\u3400-\u4dbf\uf900-\ufaff]', text))
    return kana * 5 - halfwidth * 5 - rare_cjk * 2


def read_text(path, prefer='auto'):
    data = Path(path).read_bytes()
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        pass

    if prefer == 'chinese':
        for encoding in ('gb18030', 'big5', 'cp932'):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                pass
        raise ValueError('字幕编码无法识别，请另存为 UTF-8 后重试。')

    decoded = {}
    for encoding in ('cp932', 'gb18030'):
        try:
            decoded[encoding] = data.decode(encoding)
        except UnicodeDecodeError:
            pass
    if len(decoded) == 1:
        return next(iter(decoded.values()))
    if len(decoded) == 2:
        cp_text, gb_text = decoded['cp932'], decoded['gb18030']
        cp_score, gb_score = _script_score(cp_text), _script_score(gb_text)
        if cp_score > gb_score:
            return cp_text
        if gb_score > cp_score:
            return gb_text
        return cp_text if prefer == 'japanese' else gb_text
    raise ValueError('字幕编码无法识别，请另存为 UTF-8 后重试。')


def seconds(text):
    pieces = text.strip().replace(',', '.').split(':')
    value = 0.0
    for item in pieces:
        value = value * 60 + float(item)
    return value


# Exported SRT files contain plain text, so <東京> and comparisons must survive
# another import. Only strip recognized tags, with optional style attributes.
_SRT_STYLE_TAG = re.compile(
    r'</?(?:b|i|u|s|strike|strong|em|sub|sup|br|font|span|ruby|rt|rp)'
    r'(?:\s+[\w:.-]+\s*=[^<>]*|\s*)/?>', re.IGNORECASE | re.ASCII)


def clean_srt_text(text):
    # Decode entities once, after removing tags present in the input.
    return html.unescape(_SRT_STYLE_TAG.sub('', text)).strip()


def validate_cues(cues, duration=None):
    if not cues:
        raise ValueError('没有读到带时间的字幕。')
    previous = -1
    for cue in cues:
        if cue['start'] < previous or cue['start'] < 0 or cue['end'] <= cue['start']:
            raise ValueError('字幕时间无效或顺序混乱，请先检查原字幕。')
        if duration and cue['start'] >= duration:
            raise ValueError('字幕开始时间超出视频长度，请确认字幕和视频是同一版本。')
        previous = cue['start']


def read_subtitle_pair(path, duration=None, lrc_mode='auto', prefer='auto'):
    """Split LRC by line order, never by kana detection or deduplicating text.

    Stable-sort by time, take odd/even lyrics, and keep empty time tags
    as end markers without counting them as part of a bilingual pair.
    Auto mode recognizes paired timestamps; explicit modes verify strict pairs.
    """
    text = read_text(path, prefer=prefer).replace('\r\n', '\n').replace('\r', '\n').strip()
    suffix = Path(path).suffix.lower()
    cues, chinese, notes = [], [], []
    if suffix in ('.srt', '.sbv'):
        timing_pat = (
            r'(\d+:\d{2}:\d{2}[.,]\d+)\s*-->\s*(\d+:\d{2}:\d{2}[.,]\d+)(?:\s+.*)?'
            if suffix == '.srt'
            else r'(\d+:\d{2}:\d{2}\.\d+)\s*,\s*(\d+:\d{2}:\d{2}\.\d+)'
        )
        timing_re = re.compile(timing_pat)
        for block in re.split(r'\n(?:[ \t]*\n)+', text) if text else []:
            rows = [line.strip() for line in block.split('\n')]
            if suffix == '.srt' and rows and rows[0].isdigit():
                rows = rows[1:]
            match = timing_re.fullmatch(rows[0]) if rows else None
            if not match:
                raise ValueError(f'{suffix.upper()[1:]} 字幕含有无法解析的时间条目，请检查序号、时间戳和正文。')
            body = ' '.join(filter(None, map(clean_srt_text, rows[1:])))
            if body:
                cues.append({'start': seconds(match[1]), 'end': seconds(match[2]), 'text': body})
    elif suffix == '.lrc':
        if lrc_mode not in ('auto', 'bilingual', 'single'):
            raise ValueError('未知的 LRC 排列方式。')
        offset = re.search(r'\[offset:([+-]?\d+)\]', text, re.I)
        shift = int(offset[1]) / 1000 if offset else 0
        timestamp = r'\d+:\d{2}(?::\d{2})?(?:\.\d{1,3})?'
        time_tag = re.compile(rf'\[({timestamp})\]')
        word_tag = re.compile(rf'<{timestamp}>')
        # Brackets are also valid lyric text, including lines such as "[雨]".
        metadata = re.compile(r'\[(?:(?:ar|ti|al|au|by|length|re|ve):[^\]]*|offset:[+-]?\d+)\]', re.I)
        entries, endings = [], []
        for line in text.splitlines():
            line = metadata.sub('', line)
            times = time_tag.findall(line)
            if not times:
                continue
            body = word_tag.sub('', time_tag.sub('', line)).strip()
            for stamp in times:
                start = round(max(0, seconds(stamp)+shift), 3)
                if body:
                    entries.append((start, body))
                else:
                    endings.append(start)
        entries.sort(key=lambda item: item[0])
        endings.sort()
        counts = {}
        for start, _ in entries:
            counts[start] = counts.get(start, 0) + 1
        if lrc_mode == 'auto':
            if counts and all(count == 2 for count in counts.values()):
                lrc_mode = 'bilingual'
            elif any(count > 1 for count in counts.values()):
                raise ValueError('LRC 的原文与中文未成对，无法确定排列方式。请检查是否缺行或时间戳不一致。')
            else:
                lrc_mode = 'single'
        if lrc_mode == 'bilingual':
            if len(entries) % 2 or not counts or not all(count == 2 for count in counts.values()):
                raise ValueError('双语 LRC 的原文与中文时间戳未两两成对，请检查是否缺行或错行；如果只有日语，请改用“日语 / 中文分开”模式并放到日语字幕栏。')
            primary, secondary = entries[::2], entries[1::2]
            notes.append('双语 LRC 按配对时间戳拆分，奇数行为原文，偶数行为中文。')
        else:
            primary, secondary = entries, []
            notes.append('LRC 按单语处理，保留全部非空歌词。')
        for source, target in ((primary, cues), (secondary, chinese)):
            for i, (start, body) in enumerate(source):
                next_start = source[i+1][0] if i+1 < len(source) else None
                marker = bisect_right(endings, start)
                end = next_start if next_start is not None and next_start > start else start + 1.0
                cue = {'start': start, 'end': end, 'text': body}
                if marker < len(endings) and (next_start is None or endings[marker] < next_start):
                    cue.update(end=endings[marker], lrc_end='marker')
                elif next_start is None:
                    # Keep the archive placeholder until a later end is known.
                    # This lets validate_cues report an out-of-range start.
                    cue.update(end=duration if duration and duration > start else end, lrc_end='media')
                target.append(cue)
        notes.append('LRC 按下一句或空时间标签确定结束时间。末句缺少结束标签时，日语对齐会参考剩余音频。')
        if shift:
            notes.append(f'已应用 LRC offset：{shift:+.3f} 秒。')
    else:
        raise ValueError('请选择 SRT、SBV 或 LRC 字幕。')
    validate_cues(cues, duration)
    if chinese:
        validate_cues(chinese, duration)
    return cues, chinese, list(dict.fromkeys(notes))


def read_subtitle(path, duration=None, lrc_mode='auto'):
    cues, _, notes = read_subtitle_pair(path, duration, lrc_mode)
    return cues, notes


def clean_words(segment, expected):
    words = copy.deepcopy(segment['words'])
    if ''.join(w['word'] for w in words).strip() == expected.strip():
        words[0]['word'] = words[0]['word'].lstrip()
        words[-1]['word'] = words[-1]['word'].rstrip()
    if ''.join(w['word'] for w in words) != expected:
        raise ValueError('对齐器返回的文字与原字幕不同，已停止导出，避免误改歌词。')
    merged = []
    pending, pending_tokens, count = '', [], 0
    for word in words:
        if word['end'] <= word['start']:
            count += 1
            if merged:
                merged[-1]['word'] += word['word']
                merged[-1]['tokens'] = merged[-1].get('tokens', []) + word.get('tokens', [])
            else:
                pending += word['word']
                pending_tokens += word.get('tokens', [])
            continue
        if pending:
            word['word'] = pending + word['word']
            word['tokens'] = pending_tokens + word.get('tokens', [])
            pending, pending_tokens = '', []
        if word['word']:
            merged.append(word)
    if not merged:
        raise ValueError('某句歌词未能取得有效时间，请检查原字幕的句子时间。')
    assert ''.join(w['word'] for w in merged) == expected
    return merged, count


def make_native(segments, provenance):
    segments = copy.deepcopy(segments)
    overlaps = []
    for i in range(1, len(segments)):
        left, right = segments[i-1]['words'], segments[i]['words']
        if left[-1]['end'] > right[0]['start']:
            boundary = round((left[-1]['end'] + right[0]['start']) / 2, 3)
            overlaps.append({'line': i+1, 'reason': '相邻句的重叠边界已收拢，建议试听连接处。'})
            for word in left:
                word['end'] = min(word['end'], boundary)
                word['start'] = min(word['start'], word['end'])
            for word in right:
                word['start'] = max(word['start'], boundary)
                word['end'] = max(word['end'], word['start'])
    native_segments = []
    previous_end = 0.0
    merges = 0
    flags = overlaps
    for i, segment in enumerate(segments):
        words, n = clean_words(segment, segment['text'])
        merges += n
        if n:
            flags.append({'line': i+1, 'reason': f'{n} 个无独立时间的片段已合并到相邻片段，建议试听。'})
        fixed = []
        for word in words:
            start = round(max(previous_end, float(word['start'])), 3)
            end = round(float(word['end']), 3)
            if end <= start:
                if not fixed:
                    raise ValueError(f'第 {i+1} 句与上一句的时间重叠，请检查原字幕。')
                fixed[-1]['word'] += word['word']
                merges += 1
                continue
            fixed.append({'word': word['word'], 'start': start, 'end': end})
            previous_end = end
        if sum(w.get('probability', 1) < .1 for w in words) > max(2, len(words)*.4):
            flags.append({'line': i+1, 'reason': '模型对部分文字的匹配把握较低，建议试听。'})
        native_segments.append({'id': i, 'seek': round(fixed[0]['start']*100),
            'start': fixed[0]['start'], 'end': fixed[-1]['end'], 'text': segment['text'],
            'tokens': [t for w in words for t in w.get('tokens', [])],
            'temperature': 0.0, 'avg_logprob': 0.0, 'compression_ratio': 0.0,
            'no_speech_prob': 0.0, 'words': fixed})
    result = {'delayTime': 0, 'executionTime': 0, 'id': str(uuid.uuid4()), 'status': 'COMPLETED',
        'output': {'segments': native_segments, 'detected_language': 'ja', 'transcription': 'None',
                   'translation': None, 'device': 'cpu', 'model': 'local-alignment',
                   'word_timestamps': [w for s in native_segments for w in s['words']],
                   'regrouped_word_timestamps': None},
        'local_alignment': {'tool_version': VERSION, **provenance,
                            'confidence_fields': 'Numeric compatibility placeholders, not ASR confidence.',
                            'merged_instantaneous_fragments': merges, 'review_flags': flags}}
    validate_native(result)
    return result


def validate_native(result):
    segments = result['output']['segments']
    assert result['output']['word_timestamps'] == [w for s in segments for w in s['words']]
    previous = 0
    for segment in segments:
        assert ''.join(w['word'] for w in segment['words']) == segment['text']
        assert segment['start'] == segment['words'][0]['start']
        assert segment['end'] == segment['words'][-1]['end']
        for w in segment['words']:
            assert isinstance(w['start'], (int,float)) and isinstance(w['end'], (int,float))
            assert previous <= w['start'] < w['end']
            previous = w['end']
    return True


def write_srt(native, path):
    write_cues_srt(native['output']['segments'], path)


def write_cues_srt(cues, path):
    validate_cues(cues)
    def stamp(value):
        ms = round(value*1000)
        return f'{ms//3600000:02d}:{ms//60000%60:02d}:{ms//1000%60:02d},{ms%1000:03d}'
    content = '\n\n'.join(f'{i+1}\n{stamp(s["start"])} --> {stamp(s["end"])}\n{s["text"]}'
                           for i,s in enumerate(cues)) + '\n'
    Path(path).write_text(content, encoding='utf-8')
