"""Daily, scoped cleanup. Never remove credentials, active logs or unsent alerts."""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path


def daily_cleanup(root, runtime, db, today, now=None):
    root, runtime = Path(root).resolve(), Path(runtime).resolve()
    state = runtime / 'cleanup-state.json'
    if state.exists():
        try:
            if json.loads(state.read_text())['last_day'] == str(today):
                return
        except (ValueError, KeyError):
            pass
    now = now or datetime.now(UTC)
    cutoff = now.timestamp() - 3 * 86400
    # Exact disposable scopes only; never traverse symlinks or leave the app tree.
    candidates = list(root.glob('*.html'))
    for folder in ('data', 'export-fixtures', 'staging'):
        target = root / folder
        if target.is_dir() and not target.is_symlink():
            candidates.extend(target.rglob('*'))
    for pattern in ('*-test.log', 'service.log', 'alerts.log.*'):
        candidates.extend(runtime.glob(pattern))
    candidates.extend((runtime / 'service-logs').glob('@*.s'))
    for base, pattern in ((root, '*.before-*'), (runtime, 'alerts.before-*.sqlite3')):
        backups = sorted(
            (p for p in base.glob(pattern) if p.is_file() and not p.is_symlink()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        # Keep newest code backup per source filename and newest database backup.
        preserved = set()
        for path in backups:
            group = path.name.split('.before-')[0]
            if group not in preserved:
                preserved.add(group)
            else:
                candidates.append(path)
    count = freed = 0
    for path in set(candidates):
        if path.is_symlink() or not path.is_file():
            continue
        resolved = path.resolve()
        boundary = runtime if path.is_relative_to(runtime) else root
        if not resolved.is_relative_to(boundary):
            continue
        stat = path.stat()
        if stat.st_mtime < cutoff:
            path.unlink()
            count += 1
            freed += stat.st_size
    with db:
        removed = db.execute(
            'DELETE FROM sent WHERE day < ?', (str(today - timedelta(days=3)),)
        ).rowcount
        db.execute('DELETE FROM legacy_claims WHERE legacy_id NOT IN (SELECT id FROM sent)')
    # Outbox is deliberately untouched. Reclaim deleted rows through SQLite reuse.
    state.write_text(json.dumps({'last_day': str(today), 'retention_days': 3}))
    logging.info(
        'Daily cleanup complete: files=%s bytes=%s expired_history=%s retention=3days',
        count,
        freed,
        removed,
    )
