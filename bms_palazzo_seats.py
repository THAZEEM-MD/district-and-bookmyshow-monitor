"""Standalone BookMyShow Palazzo IMAX seat-release watcher."""

import argparse
import fcntl
import logging
import re
import sqlite3
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from scrapling.fetchers import Fetcher

from network_guard import DNSPaused
from scrape_palazzo import BASE, extract
from seat_monitor import SeatCheckError, deliver_alerts, fetch_seats, init_db, save_snapshot
from telegram_alerts import (
    BMS_NETWORK,
    IST,
    ROOT,
    VENUES,
    WeeklyLogHandler,
    config,
    identity,
    matches_venue_filter,
)

INTERVAL = 60
BLOCK_PAUSE = 300
VENUE = next(venue for venue in VENUES if venue['code'] == 'PVPZ')
LISTINGS = f'{BASE}/cinemas/chennai/{VENUE["slug"]}/buytickets/PVPZ'
DATE_LINK = re.compile(r'/PVPZ/(\d{8})/?$', re.IGNORECASE)


class AccessBlocked(RuntimeError):
    pass


def discover(now, extra_dates):
    first_day = now.date()
    days = {first_day + timedelta(days=offset) for offset in range(7)}
    days.update(day for day in extra_dates if day >= first_day)
    checked = set()
    while days - checked:
        day = min(days - checked)
        checked.add(day)
        url = f'{LISTINGS}/{day:%Y%m%d}'
        page = BMS_NETWORK.request(Fetcher.get, url, timeout=20, retries=0)
        body = page.body[:65536].lower()
        if page.status in (401, 403, 429) or b'/cdn-cgi/challenge-platform/' in body:
            raise AccessBlocked(f'listing access blocked (HTTP {page.status})')
        if page.status != 200:
            logging.warning('Listing check failed day=%s HTTP=%s', day, page.status)
            continue
        if VENUE['name'] not in page.get_all_text():
            logging.warning('Listing venue could not be verified for %s', day)
            continue
        for href in page.css('a::attr(href)').getall():
            match = DATE_LINK.search(urlsplit(href).path)
            if match:
                try:
                    advertised = datetime.strptime(match[1], '%Y%m%d').date()
                except ValueError:
                    continue
                if advertised >= first_day:
                    days.add(advertised)
        if urlsplit(page.url).path.rstrip('/').split('/')[-1] != day.strftime('%Y%m%d'):
            continue
        for row in extract(page, venue_code='PVPZ'):
            if not row.get('session_id') or not matches_venue_filter(row, VENUE):
                continue
            show = datetime.strptime(f'{day} {row["showtime"]}', '%Y-%m-%d %I:%M %p').replace(
                tzinfo=IST
            )
            if show > now:
                yield (
                    day,
                    dict(
                        row,
                        venue_code='PVPZ',
                        venue_label=VENUE['label'],
                        booking_url=row.get('booking_url') or url,
                    ),
                )


def scan(db, credentials, extra_dates):
    now = datetime.now(IST)
    delivery = {'blocked': False, 'next_at': 0}
    if credentials:
        deliver_alerts(db, *credentials, delivery)
    scanned = failed = 0
    seen = set()
    for day, row in discover(now, extra_dates):
        key = identity(day, row)
        if key in seen:
            continue
        seen.add(key)
        try:
            seats = fetch_seats(row['session_id'])
        except SeatCheckError as error:
            if re.search(r'\bhttp=(401|403|429)\b', str(error)):
                raise AccessBlocked(str(error)) from error
            failed += 1
            logging.warning('Seat check failed session=%s %s', row['session_id'], error)
            continue
        scanned += 1
        released, _ = save_snapshot(
            db, key, str(day), row, seats, fixed_initial=True, allowed_rows=None
        )
        if credentials and released:
            deliver_alerts(db, *credentials, delivery)
    with db:
        for table in ('snapshots', 'initial_layouts', 'alerted_seats'):
            db.execute(f'DELETE FROM {table} WHERE day < ?', (str(now.date()),))
    logging.info('BMS seat scan complete: checked=%s failed=%s', scanned, failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--dry-run', action='store_true', help='Run one scan in memory with no Telegram delivery'
    )
    parser.add_argument(
        '--date',
        action='append',
        type=date.fromisoformat,
        default=[],
        help='Include an additional date (YYYY-MM-DD); repeat as needed',
    )
    args = parser.parse_args()
    runtime = ROOT / 'runtime'
    runtime.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(runtime / 'bms-palazzo-seats.log'), logging.StreamHandler()],
    )
    credentials = None if args.dry_run else config()
    if credentials and not credentials[1]:
        parser.error('Set TELEGRAM_CHAT_ID before starting the watcher')
    with (runtime / 'bms-palazzo-seats.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error('A Palazzo BookMyShow watcher is already running')
        with sqlite3.connect(
            ':memory:' if args.dry_run else runtime / 'bms-palazzo-seats.sqlite3'
        ) as db:
            init_db(db)
            while True:
                start = time.monotonic()
                try:
                    scan(db, credentials, args.date)
                except AccessBlocked as error:
                    logging.error('BMS watcher stopped: %s', error)
                    if args.dry_run:
                        return 2
                    time.sleep(BLOCK_PAUSE)
                    continue
                except (DNSPaused, OSError) as error:
                    logging.warning('BMS scan interrupted: %s', type(error).__name__)
                    if args.dry_run:
                        return 1
                if args.dry_run:
                    return 0
                time.sleep(max(1, INTERVAL - (time.monotonic() - start)))


if __name__ == '__main__':
    raise SystemExit(main())
