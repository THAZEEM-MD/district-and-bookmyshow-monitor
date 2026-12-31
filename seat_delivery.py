"""Independent durable District seat-alert sender; never fetches seat maps."""

import fcntl
import logging
import sqlite3
import time

from seat_monitor import init_db
from telegram_alerts import ROOT, WeeklyLogHandler, config, telegram

QUEUES = ('district-seats.sqlite3',)


def send_one(db, token, chat, source, send=telegram):
    pending = db.execute('SELECT id,text,queued_at FROM alerts ORDER BY id LIMIT 1').fetchone()
    if not pending:
        return False
    alert_id, text, queued_at = pending
    started = time.monotonic()
    send(
        token,
        'sendMessage',
        {
            'chat_id': chat,
            'text': text,
            'parse_mode': 'HTML',
            'link_preview_options': {'is_disabled': True},
        },
        timeout=10,
        max_attempts=1,
    )
    with db:
        db.execute('DELETE FROM alerts WHERE id=?', (alert_id,))
    logging.info(
        'Seat alert delivered source=%s queue_id=%s telegram_elapsed=%.2fs queued_to_delivery=%s',
        source,
        alert_id,
        time.monotonic() - started,
        f'{time.time() - queued_at:.2f}s' if queued_at else 'legacy',
    )
    return True


def main():
    runtime = ROOT / 'runtime'
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(runtime / 'seat-delivery.log'), logging.StreamHandler()],
    )
    token, chat = config()
    with (runtime / 'seat-delivery.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        blocked = {name: 0 for name in QUEUES}
        next_send = 0
        for name in QUEUES:
            if (runtime / name).exists():
                with sqlite3.connect(runtime / name, timeout=5) as db:
                    init_db(db)
        logging.info(
            'Independent seat sender started: polling=0.5s send_timeout=10s queues=%s',
            ','.join(QUEUES),
        )
        while True:
            for name in QUEUES:
                if time.monotonic() < blocked[name] or not (runtime / name).exists():
                    continue
                try:
                    with sqlite3.connect(runtime / name, timeout=5) as db:
                        if not db.execute('SELECT 1 FROM alerts LIMIT 1').fetchone():
                            continue
                        time.sleep(max(0, next_send - time.monotonic()))
                        sent = send_one(db, token, chat, name)
                        if sent:
                            next_send = time.monotonic() + 1.1
                except Exception as error:
                    blocked[name] = time.monotonic() + 15
                    logging.warning(
                        'Seat delivery pending source=%s type=%s; retry in 15s',
                        name,
                        type(error).__name__,
                    )
            time.sleep(0.5)


if __name__ == '__main__':
    main()
