"""Publish already verified files on one volume, rolling back a failed batch."""
import os
from pathlib import Path
import shutil
import tempfile


def publish_files(files):
    """Map staged paths to their destinations. Keep backups if rollback itself fails."""
    if not files:
        return
    directory = next(iter(files.values())).parent
    backup = Path(tempfile.mkdtemp(prefix='.rollback-', dir=directory))
    installed = {}
    try:
        for source, target in files.items():
            old = None
            if target.exists():
                old = backup / target.name
                try:
                    os.link(target, old)
                except OSError:  # e.g. an exFAT portable drive
                    shutil.copy2(target, old)
            source.replace(target)
            installed[target] = old
    except Exception:
        failures = []
        for target, old in reversed(installed.items()):
            try:
                if old is None:
                    target.unlink(missing_ok=True)
                else:
                    old.replace(target)
            except OSError:
                failures.append(target.name)
        if failures:
            raise RuntimeError(f'无法恢复 {"、".join(failures)}，已保留备份于 {backup}')
        shutil.rmtree(backup, ignore_errors=True)
        raise
    shutil.rmtree(backup, ignore_errors=True)
