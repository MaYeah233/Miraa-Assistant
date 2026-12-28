"""Shared FFmpeg stream selection and timing. No inference dependencies."""
import json
import math
from pathlib import Path
import subprocess


def probe_media(ffmpeg, path):
    exe = Path(ffmpeg)
    probe = exe.with_name('ffprobe' + exe.suffix)
    entries = ('format=duration,start_time:stream=index,codec_type,width,height,channels,start_time:'
               'stream_disposition=attached_pic,default')
    try:
        result = subprocess.run(
            [str(probe), '-v', 'error', '-protocol_whitelist', 'file,pipe', '-show_entries',
             entries, '-of', 'json', str(path)], capture_output=True, check=True, timeout=15,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError('无法读取音视频信息，请检查媒体文件和 FFprobe。') from error


def select_audio(probe):
    tracks = [s for s in probe.get('streams', []) if s.get('codec_type') == 'audio']
    if not tracks:
        raise ValueError('无法读取音视频：没有可用的音轨。')

    # Prefer the designated default, then the most channels, then file order.
    def priority(stream):
        disposition = stream.get('disposition') or {}
        return disposition.get('default') or 0, stream.get('channels') or 0

    stream = max(tracks, key=priority)
    return stream['index'], len(tracks)


def first_video(probe):
    return next((s for s in probe.get('streams', []) if s.get('codec_type') == 'video'
                 and not (s.get('disposition') or {}).get('attached_pic')), None)


def single_audio_timeline(probe):
    """Legacy vocals are usable only when frame zero has the same meaning."""
    tracks = [s for s in probe.get('streams', []) if s.get('codec_type') == 'audio']
    return (len(tracks) == 1 and first_video(probe) is None
            and tracks[0].get('start_time') == probe.get('format', {}).get('start_time'))


def media_duration(probe):
    try:
        seconds = float(probe.get('format', {}).get('duration', 0))
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def audio_cache_name(mode, stream_index):
    # v1 discarded the first packet's offset and didn't identify the audio stream.
    prefix = 'vocals' if mode == 'song' else 'mix'
    return f'{prefix}_16k_v2_{stream_index}.wav'


def audio_filter(duration=None):
    # FFmpeg timestamps are relative to the input seek point. Keep delayed audio
    # on that clock, including gaps, and fill a video-only tail when known.
    filters = 'aresample=async=1:first_pts=0'
    if duration and duration > 0:
        filters += f',apad=whole_dur={duration:.6f}'
    return filters
