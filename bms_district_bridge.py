"""Only check BMS when District reports >=5 fresh seat releases for one show."""

import fcntl
import hashlib
import json
import logging
import re
import sqlite3
import time
from datetime import datetime
from urllib.parse import urlsplit

from scrapling.fetchers import Fetcher

from maintenance import daily_cleanup
from scrape_palazzo import BASE, extract
from seat_alert_format import seat_alert
from seat_monitor import SeatCheckError, fetch_seats
from seat_policy import monitored_rows, release_minimum
from telegram_alerts import BMS_NETWORK, IST, ROOT, WeeklyLogHandler, config, telegram

RETRY_SECONDS = 300
MAX_ATTEMPTS = 3
EVENT_TTL = 900


def init_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS bms_release_jobs(
        id TEXT PRIMARY KEY, session TEXT, day TEXT, row_json TEXT, labels TEXT,
        created REAL, next_try REAL, attempts INTEGER DEFAULT 0,
        state TEXT DEFAULT 'pending', text TEXT, reason TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS bms_release_control(
        id INTEGER PRIMARY KEY, until REAL)""")
    db.execute('INSERT OR IGNORE INTO bms_release_control VALUES(1,0)')


def enqueue_release(db, key, day, row, labels):
    # Called inside the same transaction as District's snapshot and seat ledger.
    if row.get('venue_code') not in ('DISTRICT-PVPZ',) or len(set(labels)) < release_minimum(
        row, day, 5
    ):
        return
    init_db(db)
    labels = sorted(set(labels))
    event = hashlib.sha256(json.dumps([key, labels]).encode()).hexdigest()
    now = time.time()
    inserted = db.execute(
        """INSERT OR IGNORE INTO bms_release_jobs
        (id,session,day,row_json,labels,created,next_try) VALUES(?,?,?,?,?,?,?)""",
        (event, key, day, json.dumps(row), json.dumps(labels), now, now),
    )
    if inserted.rowcount:
        logging.info(
            'BMS trigger queued district_session=%s day=%s released=%s',
            row['session_id'],
            day,
            len(labels),
        )


def norm(value):
    return re.sub(r'[^\w]+', '', value.casefold())


class BridgeMatchError(ValueError):
    """Controlled diagnostic reason, without response bodies or credentials."""


class InsufficientConfirmedSeats(BridgeMatchError):
    """The seat map loaded but too few matching seats were available."""


def movie_key(value):
    key = norm(value)
    # Verified live: District's 2021 Part One re-release is BMS "Dune".
    return {'dunepartone2021': 'dune'}.get(key, key)


def same_show(a, b):
    if a.get('venue_code') == 'DISTRICT-SATHYAM':

        def fmt(v):
            return norm(v).replace('vision', 'vsn')

        return (
            all(
                norm(a.get(k, '')) == norm(b.get(k, '')) and a.get(k)
                for k in ('movie', 'language', 'showtime')
            )
            and norm(b.get('screen', '')) == 'sathyam'
            and fmt(a.get('format', '')) == fmt(b.get('format', ''))
        )
    return (
        bool(movie_key(a.get('movie', '')))
        and movie_key(a.get('movie', '')) == movie_key(b.get('movie', ''))
        and all(
            norm(a.get(k, '')) and norm(a.get(k, '')) == norm(b.get(k, ''))
            for k in ('language', 'format')
        )
        and datetime.strptime(a['showtime'], '%I:%M %p').time()
        == datetime.strptime(b['showtime'], '%I:%M %p').time()
        and 'IMAX' in b.get('format', '').upper()
    )


def valid_link(row, day, venue='PVPZ'):
    url = urlsplit(row.get('booking_url', ''))
    return (
        url.scheme == 'https'
        and url.hostname == 'in.bookmyshow.com'
        and re.fullmatch(
            r'/movies/chennai/seat-layout/ET\d+/' + venue + r'/\d+/' + day.replace('-', ''),
            url.path,
        )
        is not None
        and url.path.split('/')[-2] == str(row.get('session_id'))
    )


def _diagnostic_text(value):
    value = str(value or '')
    value = re.sub(r'\b\d{7,}:[A-Za-z0-9_-]{20,}\b', '[redacted]', value)
    value = re.sub(r'https?://\S+', '[url omitted]', value)
    return ''.join(c if c.isprintable() else ' ' for c in value)[:120]


def match_diagnostics(rows, row, day, venue, match_count, source):
    """Bounded public metadata only. Never include URLs, bodies or headers."""
    fields = ('movie', 'language', 'format', 'showtime', 'screen')
    expected = {k: str(row.get(k, '') or '') for k in fields}
    candidates = []
    sathyam = row.get('venue_code') == 'DISTRICT-SATHYAM'
    for candidate in rows:
        actual = {k: str(candidate.get(k, '') or '') for k in fields}
        different = []
        title_equal = (
            norm(expected['movie']) == norm(actual['movie'])
            if sathyam
            else movie_key(expected['movie']) == movie_key(actual['movie'])
        )
        if not expected['movie'] or not title_equal:
            different.append('movie')
        if not expected['language'] or norm(expected['language']) != norm(actual['language']):
            different.append('language')
        left, right = norm(expected['format']), norm(actual['format'])
        if sathyam:
            left, right = left.replace('vision', 'vsn'), right.replace('vision', 'vsn')
        if left != right or (not sathyam and not expected['format']):
            different.append('format')
        if sathyam:
            time_equal = bool(expected['showtime']) and norm(expected['showtime']) == norm(
                actual['showtime']
            )
            if norm(actual['screen']) != 'sathyam':
                different.append('screen')
        else:
            try:
                time_equal = (
                    datetime.strptime(expected['showtime'], '%I:%M %p').time()
                    == datetime.strptime(actual['showtime'], '%I:%M %p').time()
                )
            except ValueError:
                time_equal = False
            if 'IMAX' not in actual['format'].upper():
                different.append('imax_format_required')
        if not time_equal:
            different.append('showtime')
        try:
            link_ok = valid_link(candidate, day, venue)
        except (ValueError, TypeError):
            link_ok = False
        if not link_ok:
            different.append('booking_link_validation')
        candidates.append(
            {
                'session_id': _diagnostic_text(candidate.get('session_id', '')),
                'different_fields': different,
                'actual': {k: _diagnostic_text(v) for k, v in actual.items()},
            }
        )
    candidates.sort(key=lambda c: len(c['different_fields']))
    return {
        'source': source,
        'day': _diagnostic_text(day),
        'venue': venue,
        'district_session': _diagnostic_text(row.get('session_id', '')),
        'reason': 'ambiguous' if match_count > 1 else 'no_candidates' if not rows else 'no_match',
        'candidate_count': len(rows),
        'matching_sessions': match_count,
        'expected': {k: _diagnostic_text(v) for k, v in expected.items()},
        'closest_candidates': candidates[:3],
    }


def matching_row(rows, row, day, source='unspecified'):
    venue = 'PVSR' if row.get('venue_code') == 'DISTRICT-SATHYAM' else 'PVPZ'
    matches = {r['session_id']: r for r in rows if same_show(row, r) and valid_link(r, day, venue)}
    if len(matches) != 1:
        diagnostics = match_diagnostics(rows, row, day, venue, len(matches), source)
        logger = logging.info if source == 'cache' else logging.warning
        logger('BMS matching diagnostic %s', json.dumps(diagnostics, ensure_ascii=True))
        error = BridgeMatchError('show_mapping_missing_or_ambiguous')
        error.diagnostics = diagnostics
        raise error
    return next(iter(matches.values()))


def resolve_show(row, day):
    # Reuse a BMS-origin session/link only after matching date, title, language,
    # format and time. Never assume District and BMS IDs are interchangeable.
    path = ROOT / 'runtime' / 'alerts.sqlite3'
    sathyam = row.get('venue_code') == 'DISTRICT-SATHYAM'
    if path.exists() and not sathyam:
        with sqlite3.connect('file:' + str(path) + '?mode=ro', uri=True, timeout=5) as source:
            rows = [
                json.loads(r[0])
                for r in source.execute('SELECT row_json FROM seat_sessions WHERE day=?', (day,))
            ]
        try:
            return matching_row(rows, row, day, source='cache')
        except ValueError:
            pass
    datecode = day.replace('-', '')
    venue = 'PVSR' if sathyam else 'PVPZ'
    slug = 'pvr-sathyam-royapettah' if sathyam else 'pvr-palazzo-the-nexus-vijaya-mall'
    page = BMS_NETWORK.request(
        Fetcher.get,
        f'{BASE}/cinemas/CHEN/{slug}/buytickets/{venue}/{datecode}',
        timeout=20,
        retries=0,
    )
    if page.status != 200:
        raise SeatCheckError('mapping', 'http_rejected', page)
    result = matching_row(extract(page, venue), row, day, source='live')
    if sathyam:
        result = dict(result, venue_code='PVSR')
    return result


def seat_label(value):
    match = re.fullmatch(r'([A-Z]+)\s*0*(\d+)', value.strip().upper())
    return match[1] + str(int(match[2])) if match else None


def confirmed_labels(labels, seats, all_rows=False, allowed_rows='ABCDEFG'):
    available = {
        seat_label(s['label'])
        for s in seats.values()
        if s['status'] in (1, 4) and (all_rows or s.get('row') in set(allowed_rows))
    }
    return sorted(
        {
            label
            for label in labels
            if seat_label(label) in available and seat_label(label) is not None
        }
    )


def message(row, day, labels):
    return seat_alert(row, day, labels)


def process(db, token, chat, now=None, resolver=resolve_show, fetch=fetch_seats, send=telegram):
    now = time.time() if now is None else now
    jobs = db.execute(
        """SELECT id,day,row_json,labels,created,attempts,state,text
        FROM bms_release_jobs WHERE state IN ('pending','ready') AND next_try<=?
        ORDER BY created LIMIT 10""",
        (now,),
    ).fetchall()
    for job_id, day, encoded, encoded_labels, created, attempts, state, text in jobs:
        row = json.loads(encoded)
        show = datetime.strptime(day + ' ' + row['showtime'], '%Y-%m-%d %I:%M %p').replace(
            tzinfo=IST
        )
        if now >= show.timestamp() or now - created >= EVENT_TTL:
            with db:
                db.execute(
                    "UPDATE bms_release_jobs SET state='expired',reason='event_expired' WHERE id=?",
                    (job_id,),
                )
            logging.info('BMS trigger expired district_session=%s', row['session_id'])
            continue
        if state == 'pending':
            if db.execute('SELECT until FROM bms_release_control WHERE id=1').fetchone()[0] > now:
                continue
            try:
                bms = resolver(row, day)
                sathyam = row.get('venue_code') == 'DISTRICT-SATHYAM'
                seats = fetch(bms['session_id'], 'PVSR') if sathyam else fetch(bms['session_id'])
                labels = confirmed_labels(
                    json.loads(encoded_labels),
                    seats,
                    all_rows=sathyam,
                    allowed_rows=monitored_rows(row),
                )
                minimum = release_minimum(row, day, 5)
                if len(labels) < minimum:
                    reason = (
                        'fewer_than_five_released_seats_available_on_bms'
                        if minimum == 5
                        else 'no_released_seats_available_on_bms'
                    )
                    raise InsufficientConfirmedSeats(reason)
                text = message(bms, day, labels)
                with db:
                    db.execute(
                        "UPDATE bms_release_jobs SET state='ready',text=?,reason=NULL WHERE id=?",
                        (text, job_id),
                    )
                logging.info(
                    'BMS trigger confirmed session=%s seats=%s', bms['session_id'], len(labels)
                )
            except Exception as error:
                attempts += 1
                reason = (
                    str(error)
                    if isinstance(error, (SeatCheckError, BridgeMatchError))
                    else type(error).__name__
                )
                with db:
                    db.execute(
                        'UPDATE bms_release_jobs SET attempts=?,next_try=?,state=?,reason=? WHERE id=?',
                        (
                            attempts,
                            now + RETRY_SECONDS,
                            'failed' if attempts >= MAX_ATTEMPTS else 'pending',
                            reason,
                            job_id,
                        ),
                    )
                    if not isinstance(error, InsufficientConfirmedSeats):
                        db.execute(
                            'UPDATE bms_release_control SET until=? WHERE id=1',
                            (now + RETRY_SECONDS,),
                        )
                logging.warning(
                    'BMS trigger failed district_session=%s attempt=%s reason=%s; District continues',
                    row['session_id'],
                    attempts,
                    reason,
                )
                if isinstance(error, InsufficientConfirmedSeats):
                    continue
                break
        try:
            send(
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
                db.execute(
                    "UPDATE bms_release_jobs SET state='sent',reason=NULL WHERE id=?", (job_id,)
                )
            logging.info('BMS trigger alert delivered district_session=%s', row['session_id'])
            time.sleep(1.1)
        except Exception as error:
            with db:
                db.execute(
                    'UPDATE bms_release_jobs SET next_try=?,reason=? WHERE id=?',
                    (now + 60, type(error).__name__, job_id),
                )
            logging.warning('BMS trigger Telegram delivery pending type=%s', type(error).__name__)
            break
    with db:
        db.execute(
            "DELETE FROM bms_release_jobs WHERE state NOT IN ('pending','ready') AND created<?",
            (now - 3 * 86400,),
        )


def main():
    runtime = ROOT / 'runtime'
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(runtime / 'bms-trigger.log'), logging.StreamHandler()],
    )
    token, chat = config()
    with (runtime / 'bms-trigger.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        with sqlite3.connect(runtime / 'district-seats.sqlite3', timeout=10) as db:
            with db:
                init_db(db)
            logging.info(
                'BMS event worker started: District threshold=5 rows=A-G; Dune IMAX Palazzo A-H; no regular BMS polling'
            )
            cleanup_due = 0
            while True:
                try:
                    if time.time() >= cleanup_due:
                        # The regular BMS worker is stopped; retain its daily cleanup.
                        with sqlite3.connect(runtime / 'alerts.sqlite3', timeout=10) as history:
                            daily_cleanup(ROOT, runtime, history, datetime.now(IST).date())
                        cleanup_due = time.time() + 3600
                    process(db, token, chat)
                except Exception as error:
                    logging.error('BMS event worker error type=%s', type(error).__name__)
                time.sleep(5)


if __name__ == '__main__':
    main()
