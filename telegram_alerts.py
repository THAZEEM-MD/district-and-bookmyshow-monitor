"""Poll PVR Palazzo and publish newly listed IMAX shows to Telegram."""

import argparse
import json
import logging
import os
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from scrapling.fetchers import Fetcher

from maintenance import daily_cleanup
from network_guard import DNSPaused, NetworkGuard
from scrape_palazzo import BASE, IST, VENUE, extract

ROOT = Path(__file__).resolve().parent
BMS_NETWORK = NetworkGuard(
    Path(os.environ.get('BOT_DATA_DIR', str(ROOT / 'runtime'))) / 'network.sqlite3'
)


def monitor_days(today, extra=None):
    extra = () if extra is None else extra
    return sorted(
        {today + timedelta(days=i) for i in range(7)} | {day for day in extra if day >= today}
    )


VENUES = [
    {
        'code': 'PVPZ',
        'slug': 'pvr-palazzo-the-nexus-vijaya-mall',
        'name': VENUE,
        'label': 'PVR Palazzo · Nexus Vijaya Mall',
        'imax_only': True,
    },
]


def matches_venue_filter(row, venue):
    if venue.get('screen_one_only'):
        return bool(re.search(r'\bSCREEN\s*1\b', row.get('screen', ''), re.IGNORECASE))
    if venue.get('imax_only'):
        return bool(re.search(r'\bIMAX\b', row.get('format', ''), re.IGNORECASE))
    if venue.get('epiq_only'):
        screen = row.get('screen', '').strip()
        return bool(
            re.fullmatch(r'Screen\s*4', screen, re.IGNORECASE)
            or (not screen and re.search(r'\bEPIQ\b', row.get('format', ''), re.IGNORECASE))
        )
    return True


class WeeklyLogHandler(TimedRotatingFileHandler):
    """Rotate after seven days or 2,000,000 bytes; retain one archive.

    Records are kept whole, so a single oversized record can exceed the limit.
    """

    maxBytes = 2_000_000

    def __init__(self, filename):
        super().__init__(filename, when='D', interval=7, backupCount=1, encoding='utf-8', utc=True)

    def shouldRollover(self, record):
        if super().shouldRollover(record):
            return True
        if self.stream:
            self.stream.seek(0, 2)
            message = self.format(record) + self.terminator
            # Text streams translate newlines on Windows before encoding.
            size = len(
                message.replace('\n', os.linesep).encode(self.encoding, self.errors or 'strict')
            )
            return self.stream.tell() + size >= self.maxBytes
        return False

    def doRollover(self):
        # TimedRotatingFileHandler skips rotation when this date's archive
        # already exists. Size rotation can happen repeatedly on the same day;
        # replace that archive so the active file actually starts fresh.
        archive = self.rotation_filename(
            self.baseFilename
            + '.'
            + time.strftime(self.suffix, time.gmtime(self.rolloverAt - self.interval))
        )
        if os.path.exists(archive):
            os.remove(archive)
        super().doRollover()


class TelegramError(RuntimeError):
    """Safe-to-log delivery failure without token-bearing URLs."""


class PageCheckError(RuntimeError):
    """A controlled diagnostic reason, never a raw network exception."""


class BMSCooldown(PageCheckError):
    """Listing requests paused; independent District and seat workers continue."""


class BMSBackoff:
    def __init__(self, db):
        self.db = db
        db.execute(
            'CREATE TABLE IF NOT EXISTS bms_backoff(id INTEGER PRIMARY KEY, failures INTEGER, window REAL, until REAL, level INTEGER)'
        )
        db.execute('INSERT OR IGNORE INTO bms_backoff VALUES (1,0,0,0,0)')
        db.commit()

    def remaining(self, now=None):
        now = time.time() if now is None else now
        return max(
            0, self.db.execute('SELECT until FROM bms_backoff WHERE id=1').fetchone()[0] - now
        )

    def record(self, status, now=None):
        now = time.time() if now is None else now
        failures, window, until, level = self.db.execute(
            'SELECT failures,window,until,level FROM bms_backoff WHERE id=1'
        ).fetchone()
        if status == 403:
            if now - window > 120:
                failures, window = 0, now
            failures += 1
            if failures >= 3 or level:
                delay = min(300, 60 * 2 ** min(level, 3))
                until, level, failures, window = now + delay, min(level + 1, 4), 0, now
                logging.warning(
                    'BMS listing cooldown: %s seconds after repeated HTTP 403; District and seats continue independently',
                    delay,
                )
        elif status == 200 and level and now >= until:
            failures, window, until, level = 0, now, 0, 0
            logging.info('BMS listing cooldown ended: successful probe')
        with self.db:
            self.db.execute(
                'UPDATE bms_backoff SET failures=?,window=?,until=?,level=? WHERE id=1',
                (failures, window, until, level),
            )


def log_check_failure(venue, day, stage, error, page, started):
    kind = type(error).__name__
    lower = kind.lower()
    reason = (
        str(error)
        if isinstance(error, PageCheckError)
        else (
            'dns_lookup_failed'
            if 'dns' in lower
            else 'request_timeout'
            if 'timeout' in lower
            else 'tls_connection_failed'
            if 'ssl' in lower
            else 'connection_failed'
            if 'connection' in lower
            else 'unexpected_error'
        )
    )
    # Strip query strings and credentials. Never log raw exception messages/body.
    parts = urlsplit(str(getattr(page, 'url', '')))
    final_url = (parts.hostname or '') + parts.path
    logging.error(
        '%s %s: check failed stage=%s reason=%s type=%s http=%s final=%s bytes=%s elapsed=%.1fs; retry next cycle',
        venue['code'],
        day,
        stage,
        reason,
        kind,
        getattr(page, 'status', 'none'),
        final_url or 'none',
        len(getattr(page, 'body', b'') or b''),
        time.monotonic() - started,
    )


TELEGRAM_RETRY_AT = 0.0


def config():
    env_file = ROOT / '.env'
    for line in env_file.read_text(encoding='utf-8-sig').splitlines() if env_file.exists() else []:
        if line.strip() and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"\''))
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    if not token:
        raise RuntimeError('Fill TELEGRAM_BOT_TOKEN in .env first.')
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise SystemExit(
            'Invalid bot token format. Put only the BotFather token after TELEGRAM_BOT_TOKEN= in .env, with no extra text or spaces.'
        )
    return token, os.environ.get('TELEGRAM_CHAT_ID', '')


def telegram(token, method, payload, timeout=30, max_attempts=3):
    global TELEGRAM_RETRY_AT
    request = Request(
        f'https://api.telegram.org/bot{token}/{method}',
        data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json'},
    )
    for attempt in range(max_attempts):
        if time.monotonic() < TELEGRAM_RETRY_AT:
            raise TelegramError('Telegram cooldown active; messages retained for retry.')
        try:
            with urlopen(request, timeout=timeout) as response:
                result = json.load(response)
            code = result.get('error_code', 0)
            if result.get('ok'):
                return result['result']
        except HTTPError as error:
            code = error.code
            try:
                result = json.loads(error.read())
            except (ValueError, OSError):
                result = {}
        except (URLError, TimeoutError, ConnectionError):
            code, result = 503, {}
        if code == 429:
            delay = max(1, int(result.get('parameters', {}).get('retry_after', 60)))
            if delay > 20 or attempt == max_attempts - 1:
                TELEGRAM_RETRY_AT = time.monotonic() + delay
                raise TelegramError(
                    'Telegram rate limited; queued messages will retry after cooldown.'
                )
        elif code >= 500:
            delay = 2 ** (attempt + 1)
        else:
            raise TelegramError(f'Telegram rejected request (HTTP {code}); messages retained.')
        if attempt < max_attempts - 1:
            time.sleep(delay)
    raise TelegramError('Telegram retries exhausted; messages retained.')


def init_outbox(db):
    db.execute(
        'CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, day TEXT, row_json TEXT, url TEXT)'
    )


def deliver_outbox(db, token, chat):
    init_outbox(db)
    grouped = defaultdict(list)
    for _key, day, row_json, url in db.execute(
        'SELECT id,day,row_json,url FROM outbox ORDER BY day,id'
    ).fetchall():
        grouped[(day, url)].append(json.loads(row_json))
    for (day, url), rows in grouped.items():
        date = datetime.strptime(day, '%Y-%m-%d').date()
        for text, batch in messages(date, rows, url):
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
                for row in batch:
                    key = identity(date, row)
                    db.execute('INSERT OR IGNORE INTO sent VALUES (?,?)', (key, day))
                    db.execute('DELETE FROM outbox WHERE id=?', (key,))
            time.sleep(1.1)


def legacy_identity(day, row):
    fields = [str(day), row['movie_url'], row['language'], row['format'], row['showtime']]
    # Preserve Palazzo's existing history while separating other venues.
    if row.get('venue_code', 'PVPZ') != 'PVPZ':
        fields.append(row['venue_code'])
    return json.dumps(fields, ensure_ascii=False)


def identity(day, row):
    session = str(row.get('session_id', '')).strip()
    if session:
        return json.dumps(
            ['session-v2', str(day), row.get('venue_code', 'PVPZ'), session], ensure_ascii=False
        )
    return legacy_identity(day, row)


def fresh_rows(db, day, rows, repeat_all=False, migrate=True):
    """Claim each old alert for at most one session; never hide a second screen."""
    if repeat_all:
        return rows
    db.execute(
        'CREATE TABLE IF NOT EXISTS legacy_claims (legacy_id TEXT PRIMARY KEY, session_id TEXT NOT NULL)'
    )
    init_outbox(db)
    fresh = []
    for row in rows:
        key = identity(day, row)
        if db.execute('SELECT 1 FROM outbox WHERE id=?', (key,)).fetchone():
            continue
        if db.execute('SELECT 1 FROM sent WHERE id=?', (key,)).fetchone():
            continue
        old = legacy_identity(day, row)
        if key != old and db.execute('SELECT 1 FROM sent WHERE id=?', (old,)).fetchone():
            claim = db.execute(
                'SELECT session_id FROM legacy_claims WHERE legacy_id=?', (old,)
            ).fetchone()
            if claim is None or claim[0] == key:
                if migrate:
                    db.execute('INSERT OR IGNORE INTO legacy_claims VALUES (?,?)', (old, key))
                    db.execute('INSERT OR IGNORE INTO sent VALUES (?,?)', (key, str(day)))
                continue
        fresh.append(row)
    if migrate:
        db.commit()
    return fresh


def messages(day, rows, url):
    groups = defaultdict(list)
    for row in rows:
        key = (
            row['movie'],
            row['language'],
            row['format'],
            row.get('venue_code', 'PVPZ'),
            row.get('venue_label', 'PVR Palazzo · Nexus Vijaya Mall'),
            row.get('screen', '').strip(),
        )
        groups[key].append(row)
    for (movie, language, fmt, venue_code, venue_label, raw_screen), shows in groups.items():
        shows = sorted(shows, key=lambda row: datetime.strptime(row['showtime'], '%I:%M %p').time())
        screen = raw_screen
        if venue_code == 'GKCP':
            number = re.search(r'\bSCREEN\s*(\d+)\b', screen, re.IGNORECASE)
            if number:
                screen = {'1': 'RGB Atmos · Screen 1', '2': 'RGB Atmos SC2 · Screen 2'}.get(
                    number[1], screen
                )
        for start in range(0, len(shows), 12):
            batch = shows[start : start + 12]
            links = []
            for row in batch:
                link = escape(row.get('booking_url') or url, quote=True)
                label = 'Book' if row.get('booking_url') else 'Shows'
                links.append(
                    f'<code>{escape(row["showtime"].lstrip("0"))}</code> <a href="{link}">{label}</a>'
                )
            timing_lines = ['    '.join(links[i : i + 2]) for i in range(0, len(links), 2)]
            text = (
                (
                    '🔵 <b>District</b>\n'
                    if venue_code.startswith('DISTRICT-')
                    else '🔴 <b>BookMyShow</b>\n'
                )
                + f'🎬 <b>{escape(movie.upper())}</b>\n'
                f'📍 {escape(venue_label)}\n'
                + (f'📺 {escape(screen)}\n' if screen else '')
                + f'\n⭐ <b>New showtimes available</b>\n'
                f'🎞 {escape(fmt)} · {escape(language)}\n\n'
                f'🗓 <b>{day:%a, %d %b %Y}</b>\n' + '\n'.join(timing_lines)
            )
            yield text, batch


def cycle(db, token, chat, dry_run=False, repeat_all=False):
    failures = []
    for venue in VENUES:
        try:
            cycle_venue(db, token, chat, venue, dry_run, repeat_all)
        except DNSPaused:
            raise
        except Exception as error:
            failures.append(error)
    if failures:
        raise failures[0]
    logging.info('All venues checked successfully')


def cycle_venue(db, token, chat, venue, dry_run=False, repeat_all=False):
    today = datetime.now(IST).date()
    count = 0
    failures = []
    backoff = BMSBackoff(db)
    if not dry_run:
        try:
            deliver_outbox(db, token, chat)
        except TelegramError as error:
            failures.append(error)
    for day in monitor_days(today):
        if backoff.remaining() > 0:
            logging.warning(
                '%s: listing requests paused by BMS cooldown (%ss remaining)',
                venue['code'],
                round(backoff.remaining()),
            )
            failures.append(BMSCooldown('listing_cooldown'))
            break
        url = f'{BASE}/cinemas/chennai/{venue["slug"]}/buytickets/{venue["code"]}/{day:%Y%m%d}'
        page = None
        stage = 'fetch'
        request_started = time.monotonic()
        try:
            page = BMS_NETWORK.request(Fetcher.get, url, timeout=25, retries=0)
            backoff.record(page.status)
            if page.status != 200:
                raise PageCheckError('http_status_not_200')
            if page.url.rstrip('/').split('/')[-1] != day.strftime('%Y%m%d'):
                logging.info('%s %s: date unavailable (redirect); skipped', venue['code'], day)
                continue
            stage = 'validate_venue'
            if venue['name'] not in page.get_all_text():
                raise PageCheckError('expected_venue_name_missing')
            stage = 'parse'
            rows = extract(page, venue_code=venue['code'])
            if not rows:
                logging.warning(
                    '%s %s: reason=no_showtimes_parsed http=%s; may be no listings or changed markup; retaining history',
                    venue['code'],
                    day,
                    page.status,
                )
                continue
            rows = [
                dict(row, venue_code=venue['code'], venue_label=venue['label'])
                for row in rows
                if matches_venue_filter(row, venue)
            ]
            if venue['code'] == 'PVPZ' and not dry_run:
                with db:
                    db.execute(
                        'CREATE TABLE IF NOT EXISTS seat_sessions(id TEXT PRIMARY KEY,day TEXT,row_json TEXT)'
                    )
                    db.execute('DELETE FROM seat_sessions WHERE day=?', (str(day),))
                    db.executemany(
                        'INSERT OR REPLACE INTO seat_sessions VALUES (?,?,?)',
                        [
                            (identity(day, row), str(day), json.dumps(row))
                            for row in rows
                            if row.get('session_id')
                        ],
                    )
            if not rows:
                logging.info('%s %s: no matching shows listed', venue['code'], day)
                continue
            stage = 'history_and_queue'
            fresh = fresh_rows(db, day, rows, repeat_all, migrate=not dry_run)
            for text, batch in messages(day, fresh, url):
                if dry_run:
                    print(text + '\n')
                else:
                    init_outbox(db)
                    db.executemany(
                        'INSERT OR IGNORE INTO outbox VALUES (?,?,?,?)',
                        [
                            (identity(day, row), str(day), json.dumps(row, ensure_ascii=False), url)
                            for row in batch
                        ],
                    )
                    db.commit()
                count += 1
            logging.info('%s %s: %s listings, %s new', venue['code'], day, len(rows), len(fresh))
        except DNSPaused:
            raise
        except Exception as error:
            # Never log network exception strings, which could contain the bot token.
            log_check_failure(venue, day, stage, error, page, request_started)
            if isinstance(error, TelegramError):
                logging.error('%s', error)
            failures.append(error)
            continue
    if not dry_run:
        try:
            deliver_outbox(db, token, chat)
        except Exception as error:
            failures.append(error)
            logging.error('%s: queued delivery failed (%s)', venue['code'], type(error).__name__)
    if failures:
        raise failures[0]
    logging.info(
        '%s Cycle complete: %s alert messages%s',
        venue['code'],
        count,
        ' (preview only)' if dry_run else '',
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true')
    parser.add_argument(
        '--dry-run', action='store_true', help='Preview without Telegram or updating history'
    )
    parser.add_argument('--discover-channel', action='store_true')
    parser.add_argument(
        '--repeat-all',
        action='store_true',
        help='Repost all listings, including previously sent shows',
    )
    parser.add_argument(
        '--duration',
        type=int,
        help='Stop after this many seconds; only start cycles within the duration',
    )
    args = parser.parse_args()
    runtime = Path(os.environ.get('BOT_DATA_DIR', str(ROOT / 'runtime')))
    runtime.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        handlers=[WeeklyLogHandler(runtime / 'alerts.log'), logging.StreamHandler()],
    )
    if args.discover_channel:
        token, _ = config()
        updates = telegram(
            token,
            'getUpdates',
            {'timeout': 0, 'allowed_updates': ['channel_post', 'my_chat_member']},
        )
        channels = {}
        for update in updates:
            for key in ('channel_post', 'my_chat_member'):
                chat = update.get(key, {}).get('chat', {})
                if chat.get('type') == 'channel':
                    channels[chat['id']] = chat.get('title', '')
        for chat_id, title in channels.items():
            print(f'{title}: {chat_id}')
        if not channels:
            print(
                'No channel found. Add the bot as admin, post a NEW text message in the channel, then retry.'
            )
        return
    token, chat = ('', '') if args.dry_run else config()
    if not args.dry_run and not chat:
        raise RuntimeError('Fill TELEGRAM_CHAT_ID in .env first.')
    # Both platforms release the lock automatically when the process exits.
    with (runtime / 'alerts.lock').open('a+b') as lock:
        lock.seek(0)
        lock.write(b'0')
        lock.flush()
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logging.info('Another alert process is already running.')
            return
        with sqlite3.connect(runtime / 'alerts.sqlite3') as db:
            db.execute('CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY, day TEXT NOT NULL)')
            deadline = time.monotonic() + args.duration if args.duration else None
            while True:
                started = time.monotonic()
                try:
                    db.execute(
                        'CREATE TABLE IF NOT EXISTS legacy_claims (legacy_id TEXT PRIMARY KEY, session_id TEXT NOT NULL)'
                    )
                    daily_cleanup(ROOT, runtime, db, datetime.now(IST).date())
                except Exception as error:
                    logging.warning(
                        'Daily cleanup failed (%s); monitoring continues', type(error).__name__
                    )
                try:
                    cycle(db, token, chat, args.dry_run, args.repeat_all)
                except Exception:
                    if args.once or args.dry_run:
                        raise SystemExit(
                            'Check failed. See runtime/alerts.log; '
                            'no unsent alerts marked as delivered.'
                        ) from None
                if args.once or args.dry_run:
                    break
                delay = max(0, 60 - (time.monotonic() - started))
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(delay, remaining))
                    if time.monotonic() >= deadline:
                        break
                else:
                    time.sleep(delay)
            logging.info('Monitor finished; normal scheduled checks keep duplicate prevention.')


if __name__ == '__main__':
    main()
