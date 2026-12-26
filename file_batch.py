"""Publish already verified files on one volume, rolling back a failed batch."""
import os
from pathlib import Path
import shutil
import tempfile


class RollbackError(RuntimeError):
    """Some destinations could not be restored. Do not use the mixed file set."""


def publish_files(files, *, verify=None):
    """Map staged paths to their destinations. Keep backups if rollback itself fails."""
    if not files:
        return
    directory = next(iter(files.values())).parent
    backup = Path(tempfile.mkdtemp(prefix='.rollback-', dir=directory))
    installed = {}
    try:
        for index, (source, target) in enumerate(files.items()):
            old = None
            if target.exists():
                old = backup / f'{index}-{target.name}'
                try:
                    os.link(target, old)
                except OSError:  # e.g. an exFAT portable drive
                    shutil.copy2(target, old)
            source.replace(target)
            installed[target] = old
        if verify is not None:
            verify()
    except BaseException:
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
            raise RollbackError(f'无法恢复 {"、".join(failures)}，已保留备份于 {backup}')
        shutil.rmtree(backup, ignore_errors=True)
        raise
    shutil.rmtree(backup, ignore_errors=True)
