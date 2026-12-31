"""Additional Palazzo IMAX new-show alerts from District; no seat requests."""

import argparse
import fcntl
import json
import logging
import re
import sqlite3
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from district_transport import DistrictPaused, Fetcher
from telegram_alerts import (
    IST,
    WeeklyLogHandler,
    config,
    deliver_outbox,
    fresh_rows,
    identity,
    init_outbox,
    messages,
    monitor_days,
)

ROOT = Path(__file__).resolve().parent
VENUE_ID = '1022274'
URL = 'https://www.district.in/movies/pvr-palazzo-the-nexus-vijaya-mall-chennai-CD1022274'
INTERVAL = 60


def district_days(today):
    return monitor_days(today)


def page_state(page, venue_id=VENUE_ID):
    if page.status != 200:
        raise ValueError(f'District HTTP {page.status}')
    if getattr(page, 'body', b'').lstrip().startswith(b'{'):
        state = json.loads(page.body)
        if state.get('error') or str(state['meta']['cinema']['id']) != str(venue_id):
            raise ValueError('Unexpected District state')
        if not isinstance(state['pageData']['sessions'], list):
            raise ValueError('Invalid District sessions')
        for day in state['data']['sessionDates']:
            date.fromisoformat(day)
        return state
    raw = page.css('script#__NEXT_DATA__::text').get()
    data = json.loads(raw)['props']['pageProps']['data']
    if str(data.get('cinemaId')) != str(venue_id):
        raise ValueError('Unexpected District cinema')
    states = list(data['serverState'].values())
    if len(states) != 1 or str(states[0]['meta']['cinema']['id']) != str(venue_id):
        raise ValueError('Unexpected District state')
    return states[0]


def fetch_listing(venue_id, venue_url, day):
    query = urlencode(
        dict(
            meta=1,
            reqData=1,
            cinemaId=venue_id,
            date=str(day),
            version=3,
            site_id=1,
            channel='web',
            child_site_id=1,
            platform='district',
        )
    )
    guest = f'{int(time.time() * 1000)}_{uuid.uuid4().int % 10**18}_{uuid.uuid4().hex}'
    return Fetcher.get_json(
        'https://www.district.in/gw/consumer/movies/v1/cinema/sessions?' + query,
        headers={
            'Origin': 'https://www.district.in',
            'Referer': venue_url,
            'api_source': 'district',
            'x-app-type': 'ed_web',
            'x-request-id': str(uuid.uuid4()),
            'x-guest-token': guest,
        },
    )


def extract(
    page,
    state,
    day,
    now,
    venue_id=VENUE_ID,
    venue_url=URL,
    venue_code='DISTRICT-PVPZ',
    venue_label='PVR Palazzo (IMAX) · District',
    imax_only=True,
    auditorium=None,
    movie_filter=None,
):
    movies = {str(m['id']): m for m in state['meta']['movies']}
    links = {}
    for anchor in page.css('a[href*="seat-layout"]') if getattr(page, 'css', None) else []:
        link = urljoin(venue_url, anchor.attrib['href'])
        parsed = urlsplit(link)
        if parsed.scheme != 'https' or parsed.hostname != 'www.district.in':
            continue
        enc = parse_qs(parsed.query).get('encsessionid', [''])[0].split('-')
        if len(enc) >= 2 and enc[0] == str(venue_id):
            links[enc[1]] = link
    rows = {}
    for session in state['pageData']['sessions']:
        if str(session['cid']) != str(venue_id) or session['showDate'] != str(day):
            raise ValueError('District returned a different cinema or date')
        if imax_only and not re.search(r'\bIMAX\b', session.get('scrnFmt', ''), re.I):
            continue
        if auditorium and session.get('audi', '').strip().casefold() != auditorium.casefold():
            continue
        show = datetime.fromisoformat(session['showTimeISO'])
        if show.tzinfo is None:
            raise ValueError('District show time has no timezone')
        if show <= now:
            continue
        movie = movies[str(session['mid'])]
        if movie_filter and movie['name'].strip().casefold() != movie_filter.casefold():
            continue
        sid = str(session['sid'])
        rows[sid] = {
            'session_id': sid,
            'movie': movie['name'],
            'language': session['lang'],
            'format': session['scrnFmt'],
            'showtime': show.astimezone(IST).strftime('%I:%M %p'),
            'screen': ('IMAX · ' if imax_only else '') + session.get('audi', ''),
            'venue_code': venue_code,
            'venue_label': venue_label,
            'movie_url': venue_url,
            'booking_url': links.get(sid, ''),
        }
    return list(rows.values())


def init_db(db):
    db.execute('CREATE TABLE IF NOT EXISTS sent(id TEXT PRIMARY KEY,day TEXT)')
    db.execute(
        'CREATE TABLE IF NOT EXISTS legacy_claims(legacy_id TEXT PRIMARY KEY,session_id TEXT NOT NULL)'
    )
    init_outbox(db)
    db.commit()


def cycle(db, token, chat, dry_run=False):
    now = datetime.now(IST)
    allowed_days = district_days(now.date())
    if not dry_run:
        with db:
            db.execute(
                'CREATE TABLE IF NOT EXISTS seat_sessions(id TEXT PRIMARY KEY,day TEXT,row_json TEXT)'
            )
            placeholders = ','.join('?' for _ in allowed_days)
            db.execute(
                f'DELETE FROM seat_sessions WHERE day NOT IN ({placeholders})',
                [str(day) for day in allowed_days],
            )
    page = fetch_listing(VENUE_ID, URL, now.date())
    state = page_state(page)
    opened = {date.fromisoformat(d) for d in state['data']['sessionDates']}
    days = sorted(opened & set(allowed_days))
    failed = 0
    for day in days:
        url = URL + '?fromdate=' + str(day)
        try:
            selected = page if day == now.date() else fetch_listing(VENUE_ID, URL, day)
            rows = extract(selected, page_state(selected), day, now)
            if not dry_run:
                with db:
                    db.execute(
                        'CREATE TABLE IF NOT EXISTS seat_sessions(id TEXT PRIMARY KEY,day TEXT,row_json TEXT)'
                    )
                    db.execute('DELETE FROM seat_sessions WHERE day=?', (str(day),))
                    db.executemany(
                        'INSERT OR REPLACE INTO seat_sessions VALUES(?,?,?)',
                        [
                            (
                                identity(day, r),
                                str(day),
                                json.dumps(dict(r, booking_url=r.get('booking_url') or url)),
                            )
                            for r in rows
                        ],
                    )
            fresh = fresh_rows(db, day, rows, migrate=not dry_run)
            if not dry_run and fresh:
                with db:
                    db.executemany(
                        'INSERT OR IGNORE INTO sent VALUES (?,?)',
                        [(identity(day, row), str(day)) for row in fresh],
                    )
                logging.info('New-show alerts paused; %s sessions retained for seats', len(fresh))
                fresh = []
            if dry_run:
                for text, _ in messages(day, fresh, url):
                    print(text)
            else:
                with db:
                    db.executemany(
                        'INSERT OR IGNORE INTO outbox VALUES (?,?,?,?)',
                        [(identity(day, r), str(day), json.dumps(r), url) for r in fresh],
                    )
            logging.info('District %s: %s IMAX listings, %s new', day, len(rows), len(fresh))
        except DistrictPaused:
            raise
        except Exception as error:
            failed += 1
            logging.error(
                'District %s check failed type=%s; retry next cycle', day, type(error).__name__
            )
    if not dry_run:
        deliver_outbox(db, token, chat)
        with db:
            db.execute('DELETE FROM sent WHERE day < ?', (str(now.date()),))
            db.execute('DELETE FROM legacy_claims WHERE session_id NOT IN (SELECT id FROM sent)')
    logging.info(
        'District cycle complete: days=%s failed=%s pending=%s',
        len(days),
        failed,
        db.execute('SELECT count(*) FROM outbox').fetchone()[0],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    runtime = ROOT / 'runtime'
    runtime.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(runtime / 'district.log'), logging.StreamHandler()],
    )
    token, chat = ('', '') if args.dry_run else config()
    with (runtime / 'district.lock').open('a+b') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit('District worker already running') from None
        with sqlite3.connect(runtime / 'district.sqlite3') as db:
            init_db(db)
            while True:
                start = time.monotonic()
                try:
                    cycle(db, token, chat, args.dry_run)
                except DistrictPaused:
                    logging.warning('District show batch paused for connectivity recovery')
                    if args.once or args.dry_run:
                        raise SystemExit(1) from None
                    time.sleep(10)
                    continue
                except Exception as error:
                    logging.error('District cycle failed type=%s', type(error).__name__)
                    if args.once or args.dry_run:
                        raise SystemExit(1) from None
                if args.once or args.dry_run:
                    break
                time.sleep(max(1, INTERVAL - (time.monotonic() - start)))


if __name__ == '__main__':
    main()
