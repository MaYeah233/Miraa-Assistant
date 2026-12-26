from pathlib import Path
import json
import sys
import traceback

_APP_ROOT = str(Path(__file__).resolve().parent)
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

from workflow import read_json, run_jobs

if hasattr(sys.stdout, 'reconfigure'): sys.stdout.reconfigure(encoding='utf-8', errors='replace')


def emit(event, **details):
    print(json.dumps({'event': event, **details}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    try:
        from engine import devices
        if sys.argv[1] == '--probe':
            backend = sys.argv[2]
            overlay = devices.overlay_path(backend)
            if overlay.is_dir():
                # Don't let an otherwise working CT2 result select a broken
                # torch installation for the entire batch.
                from engine.setup_acceleration import verify_overlay
                verify_overlay(overlay)
            print(json.dumps(devices.inspect_runtime(backend), ensure_ascii=False), flush=True)
            sys.exit(0)
        manifest = read_json(sys.argv[1])
        devices.prepare_worker(manifest['settings'], emit)
        run_jobs(manifest['jobs'], manifest['settings'], manifest['output'], manifest['cancel_file'], emit)
    except Exception as error:
        emit('fatal', message=str(error))
        traceback.print_exc()
        sys.exit(1)
