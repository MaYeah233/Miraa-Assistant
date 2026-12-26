"""Preserve translated text while matching one-to-one native sentence times."""
import math
import re

STAMP = r'(\d+):([0-5]\d):([0-5]\d)[,.](\d{1,3})'
TIMING = re.compile(r'^' + STAMP + r'\s*-->\s*' + STAMP + r'(?:\s+.*)?$')


def parse_srt(text, label='中文字幕'):
    stripped = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not stripped:
        return []
    cues = []
    for block in re.split(r'\n(?:[ \t]*\n)+', stripped):
        lines = block.split('\n')
        if lines and lines[0].strip().isdigit(): lines = lines[1:]
        match = TIMING.fullmatch(lines[0].strip()) if lines else None
        if not match or len(lines) < 2 or not '\n'.join(lines[1:]).strip():
            raise ValueError(f'{label}含有无法解析的 SRT 条目，请检查时间戳和文字。')
        def millis(group):
            hour, minute, second, fraction = group
            return ((int(hour) * 60 + int(minute)) * 60 + int(second)) * 1000 + int(fraction.ljust(3, '0'))
        start, end = millis(match.groups()[:4]), millis(match.groups()[4:])
        if end <= start: raise ValueError(f'{label}的结束时间必须晚于开始时间。')
        cues.append({'start': start, 'end': end, 'text': '\n'.join(lines[1:])})
    return cues


def timestamp(value):
    seconds, milliseconds = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}'


def synchronize_chinese(text, segments):
    return synchronize_cues(parse_srt(text), segments)


def synchronize_cues(cues, segments):
    if len(cues) != len(segments):
        raise ValueError(f'中文有 {len(cues)} 句，日语有 {len(segments)} 句，不能按顺序一一同步。'
                         '请先配好句子；若要使用原时间，可取消“中文逐句跟随日语”。')
    blocks = []
    previous_end = 0
    for index, (cue, segment) in enumerate(zip(cues, segments), 1):
        values = (segment.get('start'), segment.get('end'))
        if any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise ValueError('日语句子的起止时间无效。')
        start, end = (round(value * 1000) for value in values)
        if not previous_end <= start < end:
            raise ValueError('日语句子时间重叠，不能生成一一对应的中文字幕。')
        previous_end = end
        blocks.append(f'{index}\n{timestamp(start)} --> {timestamp(end)}\n{cue["text"]}')
    return '\n\n'.join(blocks) + '\n', {'lines': len(cues), 'text_preserved': True}
