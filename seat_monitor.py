"""Read-only Palazzo IMAX seat reopening monitor. Never selects or holds seats."""

import fcntl
import json
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from scrapling.fetchers import Fetcher

from district_transport import DistrictPaused
from network_guard import DNSPaused
from seat_alert_format import seat_alert
from seat_policy import monitored_rows, release_minimum
from telegram_alerts import BMS_NETWORK, IST, WeeklyLogHandler, config, monitor_days, telegram

ROOT = Path(__file__).resolve().parent
POLL_INTERVAL_SECONDS = 240


class SeatCheckError(ValueError):
    """Controlled diagnostic fields, without response content or credentials."""

    def __init__(self, stage, reason, response):
        super().__init__(
            f'stage={stage} reason={reason} http={response.status} bytes={len(response.body)}'
        )


def parse_seats(raw):
    if not isinstance(raw, str) or '||' not in raw:
        raise ValueError('No complete plaintext seat layout')
    areas, grid = raw.split('||', 1)
    if not areas or not grid:
        raise ValueError('Empty layout')
    seats = {}
    for line in grid.split('|'):
        fields = line.split(':')
        if len(fields) < 3:
            continue
        row_id, row_name = fields[:2]
        if not row_id:
            continue
        for item in fields[2:]:
            parts = item.split('+')
            token = parts[0]
            if len(token) < 3 or not token[1].isdigit() or not token[2:].isdigit():
                raise ValueError('Unrecognized seat token')
            status = int(token[1])
            if status == 0:
                continue  # Gangway, not a real seat.
            key = f'{token[0]}:{row_id}:{token[2:]}'
            number = (
                parts[1]
                if len(parts) > 1 and parts[1] not in ('0', '00', '')
                else str(int(token[2:]))
            )
            if key in seats:
                raise ValueError('Duplicate seat identifier')
            seats[key] = {
                'status': status,
                'label': f'{row_name or row_id}{number}',
                'row': (row_name or row_id).strip().upper(),
            }
    if len(seats) < 20:
        raise ValueError('Incomplete or unsupported auditorium layout')
    return seats


def reopened_keys(old, new):
    if set(old) != set(new):
        return []  # Layout changed: establish a fresh baseline instead of false releases.
    return [key for key in new if old[key]['status'] == 2 and new[key]['status'] in (1, 4)]


def reopened(old, new):
    return [new[key]['label'] for key in reopened_keys(old, new)]


def init_db(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY,day TEXT,state TEXT);
        CREATE TABLE IF NOT EXISTS initial_layouts(id TEXT PRIMARY KEY,day TEXT,state TEXT);
        CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY AUTOINCREMENT,text TEXT);
        CREATE TABLE IF NOT EXISTS alerted_seats(
            session TEXT NOT NULL, seat TEXT NOT NULL, day TEXT NOT NULL,
            PRIMARY KEY(session,seat));
    """)
    if 'queued_at' not in {r[1] for r in db.execute('PRAGMA table_info(alerts)')}:
        db.execute('ALTER TABLE alerts ADD COLUMN queued_at REAL')
    db.commit()


def fetch_seats(session, venue_code='PVPZ'):
    response = BMS_NETWORK.request(
        Fetcher.post,
        'https://services-in.bookmyshow.com/doTrans.aspx',
        data={
            'strAppCode': 'SB',
            'lngTransactionIdentifier': '0',
            'strCommand': 'GETSEATLAYOUT',
            'strVenueCode': venue_code,
            'strParam1': session,
            'strParam2': 'WEB',
            'strParam5': 'Y',
            'strParam6': 'Y',
            'strParam7': 'N',
            'strFormat': 'json',
        },
        headers={'Origin': 'https://in.bookmyshow.com', 'Referer': 'https://in.bookmyshow.com/'},
        timeout=20,
        retries=0,
    )
    if response.status != 200:
        raise SeatCheckError('response', 'http_rejected', response)
    try:
        payload = json.loads(response.body)
    except (ValueError, UnicodeError):
        raise SeatCheckError('decode', 'invalid_json', response) from None
    result = payload.get('BookMyShow') if isinstance(payload, dict) else None
    if not isinstance(result, dict):
        raise SeatCheckError('response', 'missing_result', response)
    if str(result.get('blnSuccess')).lower() != 'true':
        raise SeatCheckError('response', 'endpoint_rejected', response)
    raw = result.get('strData')
    if not isinstance(raw, str) or not raw:
        raise SeatCheckError('layout', 'missing_layout', response)
    try:
        return parse_seats(raw)
    except ValueError as error:
        reasons = {
            'No complete plaintext seat layout': 'unsupported_layout',
            'Empty layout': 'empty_layout',
            'Unrecognized seat token': 'invalid_seat_token',
            'Duplicate seat identifier': 'duplicate_seat',
            'Incomplete or unsupported auditorium layout': 'incomplete_layout',
        }
        raise SeatCheckError(
            'layout', reasons.get(str(error), 'invalid_layout'), response
        ) from None


def save_snapshot(
    db,
    key,
    day,
    row,
    seats,
    on_release=None,
    min_alert_seats=1,
    allowed_rows='ABCDEFG',
    fixed_initial=False,
):
    allowed_rows = monitored_rows(row, allowed_rows)
    allowed_rows = None if allowed_rows is None else set(allowed_rows)
    previous = db.execute('SELECT state FROM snapshots WHERE id=?', (key,)).fetchone()
    initial = (
        db.execute('SELECT state FROM initial_layouts WHERE id=?', (key,)).fetchone()
        if fixed_initial
        else None
    )
    if fixed_initial and not initial:
        candidates = []
    elif previous:
        candidates = reopened_keys(json.loads(previous[0]), seats)
    elif row.get('confirmed_zero_availability'):
        # Sathyam's public listing previously confirmed zero available seats.
        # A later first readable map can prove an opening even without an old grid.
        old = {key: dict(seat, status=2) for key, seat in seats.items()}
        candidates = reopened_keys(old, seats)
    else:
        candidates = []
    if fixed_initial and initial:
        starting = json.loads(initial[0])
        candidates = (
            [k for k in candidates if starting[k]['status'] == 2]
            if set(starting) == set(seats)
            else []
        )
    changed = []
    with db:
        if fixed_initial and not initial:
            db.execute('INSERT INTO initial_layouts VALUES(?,?,?)', (key, day, json.dumps(seats)))
            logging.info(
                'Fixed initial layout saved session=%s seats=%s initially_unavailable=%s',
                row.get('session_id', key),
                len(seats),
                sum(s['status'] == 2 for s in seats.values()),
            )
        for seat in candidates:
            if allowed_rows is not None and seats[seat].get('row', '') not in allowed_rows:
                continue
            if not db.execute(
                'SELECT 1 FROM alerted_seats WHERE session=? AND seat=?', (key, seat)
            ).fetchone():
                changed.append(seats[seat]['label'])
        if len(changed) < release_minimum(row, day, min_alert_seats):
            changed = []
        else:
            for seat in candidates:
                if allowed_rows is None or seats[seat].get('row', '') in allowed_rows:
                    db.execute(
                        'INSERT OR IGNORE INTO alerted_seats VALUES (?,?,?)', (key, seat, day)
                    )
        db.execute('INSERT OR REPLACE INTO snapshots VALUES (?,?,?)', (key, day, json.dumps(seats)))
        if changed and on_release:
            on_release(db, key, day, row, changed)
        if changed:
            text = seat_alert(
                row, day, changed, district=row.get('venue_code', '').startswith('DISTRICT-')
            )
            db.execute('INSERT INTO alerts(text,queued_at) VALUES (?,?)', (text, time.time()))
    return len(changed), previous is None


def deliver_alerts(db, token, chat, delivery):
    """Drain durable alerts immediately, with one retry opportunity per cycle."""
    if delivery['blocked']:
        return
    for alert_id, text in db.execute('SELECT id,text FROM alerts ORDER BY id').fetchall():
        try:
            time.sleep(max(0, delivery['next_at'] - time.monotonic()))
            started = time.monotonic()
            telegram(
                token,
                'sendMessage',
                {
                    'chat_id': chat,
                    'text': text,
                    'parse_mode': 'HTML',
                    'link_preview_options': {'is_disabled': True},
                },
            )
            with db:
                db.execute('DELETE FROM alerts WHERE id=?', (alert_id,))
            delivery['next_at'] = time.monotonic() + 1.1
            logging.info(
                'Seat alert delivered queue_id=%s telegram_elapsed=%.2fs',
                alert_id,
                time.monotonic() - started,
            )
        except Exception as error:
            logging.error(
                'Seat alert queued type=%s; delivery deferred until next cycle',
                type(error).__name__,
            )
            delivery['blocked'] = True
            return


def layout_results(jobs, fetch, workers):
    if workers == 1:
        for key, day, row in jobs:
            yield key, day, row, partial(fetch, row, day)
        return
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(fetch, row, day): (key, day, row) for key, day, row in jobs}
        try:
            for future in as_completed(futures):
                yield (*futures[future], future.result)
        finally:
            for future in futures:
                future.cancel()


def cycle(
    db,
    token,
    chat,
    source_name='alerts.sqlite3',
    fetch_layout=None,
    movie_filter=None,
    on_release=None,
    allowed_days=None,
    min_alert_seats=1,
    deliver_inline=True,
    allowed_rows='ABCDEFG',
    fixed_initial=False,
    workers=1,
    priority_days=(),
):
    fetch_layout = fetch_layout or fetch_seats
    source = sqlite3.connect(ROOT / 'runtime' / source_name, timeout=10)
    sessions = source.execute('SELECT id,day,row_json FROM seat_sessions').fetchall()
    source.close()
    now = datetime.now(IST)
    days = {
        str(day) for day in (monitor_days(now.date()) if allowed_days is None else allowed_days)
    }
    scanned = failed = 0
    delivery = {'blocked': False, 'next_at': 0}
    jobs = []
    for key, day, encoded in sessions:
        row = json.loads(encoded)
        if movie_filter and movie_filter.casefold() not in row.get('movie', '').casefold():
            continue
        if day not in days:
            continue
        show = datetime.strptime(day + ' ' + row['showtime'], '%Y-%m-%d %I:%M %p').replace(
            tzinfo=IST
        )
        if show <= now:
            continue
        jobs.append((key, day, row))

    def fetch(row, day):
        return (
            fetch_layout(row, day)
            if source_name != 'alerts.sqlite3'
            else fetch_layout(row['session_id'])
        )

    if priority_days:
        jobs.sort(key=lambda job: job[1] not in priority_days)
        priority_count = sum(day in priority_days for _, day, _ in jobs)
        logging.info('Priority seat checks queued first: %s of %s shows', priority_count, len(jobs))
    results = layout_results(jobs, fetch, workers)
    try:
        for key, day, row, result in results:
            try:
                seats = result()
                count, baseline = save_snapshot(
                    db,
                    key,
                    day,
                    row,
                    seats,
                    on_release,
                    min_alert_seats,
                    allowed_rows,
                    fixed_initial,
                )
                logging.info(
                    'Seat snapshot session=%s day=%s seats=%s baseline=%s reopened=%s',
                    row['session_id'],
                    day,
                    len(seats),
                    baseline,
                    count,
                )
                scanned += 1
                if count and deliver_inline:
                    # The snapshot, dedup ledger and message are committed first.
                    deliver_alerts(db, token, chat, delivery)
            except (DNSPaused, DistrictPaused):
                raise
            except Exception as error:
                failed += 1
                logging.error(
                    'Seat check failed session=%s day=%s type=%s; previous snapshot retained',
                    row['session_id'],
                    day,
                    type(error).__name__,
                )
                if isinstance(error, SeatCheckError):
                    logging.error('Seat diagnostic session=%s %s', row['session_id'], error)
    finally:
        results.close()
    if deliver_inline:
        deliver_alerts(db, token, chat, delivery)
    with db:
        cutoff = str(now.date() - timedelta(days=3))
        db.execute('DELETE FROM snapshots WHERE day < ?', (cutoff,))
        db.execute('DELETE FROM initial_layouts WHERE day < ?', (cutoff,))
        db.execute('DELETE FROM alerted_seats WHERE day < ?', (cutoff,))
    logging.info(
        'Seat cycle complete: scanned=%s failed=%s pending=%s',
        scanned,
        failed,
        db.execute('SELECT count(*) FROM alerts').fetchone()[0],
    )


def main(
    prefix='seats',
    source_name='alerts.sqlite3',
    fetch_layout=None,
    poll_interval=POLL_INTERVAL_SECONDS,
    movie_filter=None,
    on_release=None,
    min_alert_seats=1,
    deliver_inline=True,
    fixed_initial=False,
    workers=1,
    priority_days=(),
):
    runtime = ROOT / 'runtime'
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(runtime / (prefix + '.log')), logging.StreamHandler()],
    )
    token, chat = config()
    with (runtime / (prefix + '.lock')).open('a+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        with sqlite3.connect(runtime / (prefix + '.sqlite3')) as db:
            init_db(db)
            logging.info('Seat monitor started: target interval=%s seconds', poll_interval)
            logging.info('Concurrent seat requests: %s', workers)
            logging.info('Seat monitor movie scope=%s', movie_filter or 'all monitored movies')
            logging.info(
                'Seat alert minimum new seats per show per check=%s rows=A-G; Dune IMAX at Palazzo/Luxe uses A-H',
                min_alert_seats,
            )
            logging.info(
                'Seat delivery mode=%s', 'inline' if deliver_inline else 'independent sender'
            )
            logging.info('Fixed initial seat eligibility=%s', fixed_initial)
            while True:
                start = time.monotonic()
                try:
                    cycle(
                        db,
                        token,
                        chat,
                        source_name,
                        fetch_layout,
                        movie_filter,
                        on_release,
                        min_alert_seats=min_alert_seats,
                        deliver_inline=deliver_inline,
                        fixed_initial=fixed_initial,
                        workers=workers,
                        priority_days=priority_days,
                    )
                except DistrictPaused:
                    logging.warning('District seat batch paused for connectivity recovery')
                    time.sleep(10)
                    continue
                except Exception as error:
                    logging.error('Seat cycle failed type=%s', type(error).__name__)
                time.sleep(max(1, poll_interval - (time.monotonic() - start)))


if __name__ == '__main__':
    main()
