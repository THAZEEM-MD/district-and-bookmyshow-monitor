"""Unit tests for core parsing, seat diffing, policy, formatting, and guard logic."""

import importlib.util
import sqlite3
import sys
import types
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Allow running offline unit tests even when scrapling is not installed in the test environment.
if importlib.util.find_spec('scrapling') is None:
    _scrapling = types.ModuleType('scrapling')
    _scrapling.Selector = object
    _fetchers = types.ModuleType('scrapling.fetchers')
    _fetchers.Fetcher = object
    _fetchers.FetcherSession = object
    sys.modules['scrapling'] = _scrapling
    sys.modules['scrapling.fetchers'] = _fetchers

from district_seats import parse_layout  # noqa: E402
from district_transport import DistrictConnectionError, DistrictGuard, DistrictPaused  # noqa: E402
from maintenance import daily_cleanup  # noqa: E402
from seat_alert_format import seat_alert, seat_ranges  # noqa: E402
from seat_monitor import init_db, parse_seats, reopened_keys, save_snapshot  # noqa: E402
from seat_policy import monitored_rows, release_minimum  # noqa: E402


def test_seat_policy_rules():
    dune_row = {'venue_code': 'DISTRICT-PVPZ', 'movie': 'Dune: Part Three', 'format': 'IMAX 2D'}
    other_row = {'venue_code': 'DISTRICT-PVPZ', 'movie': 'Interstellar', 'format': 'IMAX 2D'}

    assert monitored_rows(dune_row) == 'ABCDEFGH'
    assert monitored_rows(other_row) == 'ABCDEFG'
    assert release_minimum(dune_row, '2026-12-16', 5) == 1
    assert release_minimum(dune_row, '2026-12-15', 5) == 5
    assert release_minimum(other_row, '2026-12-20', 5) == 5


def test_seat_ranges_and_alert_format():
    assert seat_ranges(['E7', 'E5', 'E6', 'A1', 'A3']) == 'A1, A3, E5–E7'

    row = {
        'movie': 'Dune <IMAX>',
        'venue_code': 'DISTRICT-PVPZ',
        'format': 'IMAX 2D',
        'showtime': '07:30 PM',
        'booking_url': 'https://www.district.in/example',
    }
    html = seat_alert(row, '2026-12-31', ['E5', 'E6', 'E7'], district=True)
    assert 'Dune &lt;IMAX&gt;' in html
    assert '🟣 District' in html
    assert 'E5–E7' in html
    assert 'PVR Palazzo (IMAX)' in html


def test_parse_bms_seats_and_district_layout():
    # 20 seats in row E (statuses: E1..E10 unavailable=2, E11..E20 available=1)
    tokens = [f'A2{i:02d}+{i}' for i in range(1, 11)] + [f'A1{i:02d}+{i}' for i in range(11, 21)]
    raw = 'A:IMAX||1:E:' + ':'.join(tokens) + ':A099'
    seats = parse_seats(raw)
    assert len(seats) == 20
    assert seats['A:1:01'] == {'status': 2, 'label': 'E1', 'row': 'E'}
    assert seats['A:1:11'] == {'status': 1, 'label': 'E11', 'row': 'E'}

    payload = {
        'seatLayout': {
            'colAreas': {
                'objArea': {
                    'AreaCode': 'A',
                    'objRow': {
                        'PhyRowId': 'e',
                        'GridRowId': 1,
                        'objSeat': [
                            {'GridSeatNum': i, 'SeatStatus': 0 if i > 10 else 1, 'seatNumber': i}
                            for i in range(1, 21)
                        ],
                    },
                }
            }
        }
    }
    district = parse_layout(payload)
    assert len(district) == 20
    assert district['A:1:1']['status'] == 2
    assert district['A:1:11']['status'] == 1


def test_save_snapshot_fixed_initial_and_dedup():
    db = sqlite3.connect(':memory:')
    init_db(db)
    row = {
        'session_id': '12345',
        'movie': 'Test Movie',
        'venue_code': 'PVPZ',
        'format': 'IMAX 2D',
        'showtime': '06:00 PM',
        'booking_url': 'https://in.bookmyshow.com/example',
    }
    initial = {f'A:1:{i:02d}': {'status': 2, 'label': f'E{i}', 'row': 'E'} for i in range(1, 21)}

    # First snapshot establishes a silent baseline.
    count, is_baseline = save_snapshot(db, 'sess-1', '2026-12-31', row, initial, fixed_initial=True)
    assert (count, is_baseline) == (0, True)

    # Reopen two seats -> alert queued once.
    updated = {k: dict(v) for k, v in initial.items()}
    updated['A:1:01']['status'] = 1
    updated['A:1:02']['status'] = 1
    assert reopened_keys(initial, updated) == ['A:1:01', 'A:1:02']

    count, is_baseline = save_snapshot(db, 'sess-1', '2026-12-31', row, updated, fixed_initial=True)
    assert (count, is_baseline) == (2, False)
    assert db.execute('SELECT count(*) FROM alerts').fetchone()[0] == 1

    # Re-closing and reopening the same seats does not re-alert (deduped in alerted_seats).
    save_snapshot(db, 'sess-1', '2026-12-31', row, initial, fixed_initial=True)
    count, _ = save_snapshot(db, 'sess-1', '2026-12-31', row, updated, fixed_initial=True)
    assert count == 0


def test_district_guard_pauses_and_recovers(tmp_path):
    now = [1000.0]

    class FakeClient:
        def __init__(self):
            self.fail_dns = True
            self.probe_ok = False

        def call(self, method, url='', **kwargs):
            if method == 'probe':
                return {
                    'independent_dns': self.probe_ok,
                    'district_dns': self.probe_ok,
                    'api_dns': self.probe_ok,
                }
            if self.fail_dns:
                raise DistrictConnectionError('dns')
            return {'ok': True}

    client = FakeClient()
    guard = DistrictGuard(tmp_path / 'net.sqlite3', client, clock=lambda: now[0])

    try:
        guard.request('get_json', 'https://www.district.in/')
        raise AssertionError('Expected DistrictPaused')
    except DistrictPaused:
        pass

    # Still within 30s pause window.
    now[0] += 10
    try:
        guard.request('get_json', 'https://www.district.in/')
        raise AssertionError('Expected DistrictPaused during cooldown')
    except DistrictPaused:
        pass

    # After 30s, recovery probe succeeds and normal requests resume.
    now[0] += 25
    client.fail_dns = False
    client.probe_ok = True
    assert guard.request('get_json', 'https://www.district.in/') == {'ok': True}


def test_daily_cleanup_preserves_outbox_and_env(tmp_path):
    root = tmp_path / 'app'
    runtime = root / 'runtime'
    runtime.mkdir(parents=True)
    env_file = root / '.env'
    env_file.write_text('TELEGRAM_BOT_TOKEN=123:abc\n', encoding='utf-8')
    stale_html = root / 'old.html'
    stale_html.write_text('<html></html>', encoding='utf-8')

    old_ts = (datetime(2026, 12, 31, tzinfo=UTC) - timedelta(days=5)).timestamp()
    import os

    os.utime(stale_html, (old_ts, old_ts))

    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE sent (id TEXT PRIMARY KEY, day TEXT NOT NULL)')
    db.execute('CREATE TABLE legacy_claims (legacy_id TEXT PRIMARY KEY, session_id TEXT NOT NULL)')
    db.execute('CREATE TABLE outbox (id TEXT PRIMARY KEY, day TEXT, row_json TEXT, url TEXT)')
    db.execute("INSERT INTO sent VALUES ('old', '2026-12-20'), ('recent', '2026-12-30')")
    db.execute("INSERT INTO outbox VALUES ('pending', '2026-12-20', '{}', 'https://example.com')")

    daily_cleanup(
        root,
        runtime,
        db,
        today=date(2026, 12, 31),
        now=datetime(2026, 12, 31, tzinfo=UTC),
    )

    assert env_file.exists()
    assert not stale_html.exists()
    assert [r[0] for r in db.execute('SELECT id FROM sent').fetchall()] == ['recent']
    assert [r[0] for r in db.execute('SELECT id FROM outbox').fetchall()] == ['pending']
