"""Palazzo IMAX showtime discovery and new-show alerts from BookMyShow."""

import argparse
import asyncio
import fcntl
import json
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from scrapling.fetchers import FetcherSession

from scrape_palazzo import extract
from telegram_alerts import (
    IST,
    ROOT,
    WeeklyLogHandler,
    config,
    deliver_outbox,
    identity,
    init_outbox,
)

BASE = 'https://in.bookmyshow.com/cinemas/CHEN/pvr-palazzo-the-nexus-vijaya-mall/buytickets/PVPZ'
INTERVAL = 60
BLOCK_PAUSE = 300


class AccessBlocked(Exception):
    def __init__(self, status, day):
        self.status, self.day = status, day
        super().__init__(f'HTTP {status} or challenge for {day}')


async def discover(session, today):
    days = {today + timedelta(days=i) for i in range(7)}
    listings = []
    for day in sorted(days):
        url = f'{BASE}/{day:%Y%m%d}'
        page = await session.get(url, timeout=8, retries=0)
        title = page.css('title::text').get('').casefold()
        if (
            page.status in (401, 403, 429)
            or title.startswith(('just a moment', 'access denied', 'attention required'))
            or page.css('form#challenge-form')
        ):
            raise AccessBlocked(page.status, day)
        if page.status != 200:
            raise RuntimeError(f'Listing fetch returned HTTP {page.status} for {day}')
        if urlsplit(page.url).path.rstrip('/').split('/')[-1] != f'{day:%Y%m%d}':
            continue
        if 'palazzo' not in title:
            raise RuntimeError(f'Listing venue could not be verified for {day}')
        for row in extract(page):
            if 'IMAX' not in row.get('format', '').upper():
                continue
            link = urlsplit(row.get('booking_url') or '')
            if not (
                link.scheme == 'https'
                and link.hostname == 'in.bookmyshow.com'
                and '/seat-layout/' in link.path
                and '/PVPZ/' in link.path
                and link.path.endswith(f'/{day:%Y%m%d}')
            ):
                row['booking_url'] = ''
            listings.append(
                (identity(day, row), str(day), json.dumps(row, ensure_ascii=False), url)
            )
    return listings


def save(db, listings, today):
    seeded = db.execute("SELECT 1 FROM settings WHERE key='seeded'").fetchone()
    with db:
        if not seeded and listings:
            db.executemany(
                'INSERT OR IGNORE INTO sent VALUES (?,?)',
                ((key, day) for key, day, _, _ in listings),
            )
            db.execute("INSERT INTO settings VALUES ('seeded')")
        elif seeded:
            db.executemany(
                'INSERT OR IGNORE INTO outbox SELECT ?,?,?,? WHERE NOT EXISTS '
                '(SELECT 1 FROM sent WHERE id=?)',
                ((*row, row[0]) for row in listings),
            )
        db.execute('DELETE FROM sent WHERE day<?', (str(today),))
    return bool(seeded)


async def run(db, production, once):
    async with FetcherSession() as session:
        while True:
            started = time.monotonic()
            try:
                today = datetime.now(IST).date()
                listings = await discover(session, today)
                seeded = save(db, listings, today)
                logging.info(
                    'BMS listing scan: %d IMAX shows%s in %.2fs',
                    len(listings),
                    '' if seeded else ' (initial baseline)',
                    time.monotonic() - started,
                )
                if production:
                    deliver_outbox(db, *production)
            except AccessBlocked as error:
                logging.warning('BMS listing checks paused for %ss: %s', BLOCK_PAUSE, error)
                if once:
                    return 2
                await asyncio.sleep(BLOCK_PAUSE)
                continue
            except Exception as error:
                logging.error('BMS listing cycle failed: %s', type(error).__name__)
                if once:
                    return 1
            if once:
                return 0
            await asyncio.sleep(max(1, INTERVAL - (time.monotonic() - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--dry-run', action='store_true', help='Scan once in memory without sending messages'
    )
    args = parser.parse_args()
    runtime = ROOT / 'runtime'
    runtime.mkdir(exist_ok=True)
    log = runtime / 'bms-palazzo-listings.log'
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(log), logging.StreamHandler()],
    )
    production = None
    if not args.dry_run:
        production = config()
        if not production[1]:
            parser.error('Set TELEGRAM_CHAT_ID')
    lock_path = runtime / 'bms-palazzo-listings.lock'
    with lock_path.open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with sqlite3.connect(
            ':memory:' if args.dry_run else runtime / 'bms-palazzo-listings.sqlite3'
        ) as db:
            db.execute('CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY)')
            db.execute('CREATE TABLE IF NOT EXISTS sent(id TEXT PRIMARY KEY, day TEXT NOT NULL)')
            init_outbox(db)
            return asyncio.run(run(db, production, args.dry_run))


if __name__ == '__main__':
    raise SystemExit(main())
