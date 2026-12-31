"""Palazzo IMAX seat releases through District's public guest seat-map request."""

import json
import time
import uuid
from queue import SimpleQueue

from district_transport import DeadlineClient, DistrictGuard, Fetcher
from seat_monitor import SeatCheckError, main


def parse_layout(payload):
    if not isinstance(payload, dict) or payload.get('error'):
        raise ValueError('District rejected layout')
    areas = (payload.get('seatLayout') or {}).get('colAreas', {}).get('objArea', [])
    if isinstance(areas, dict):
        areas = [areas]
    seats = {}
    for area in areas:
        rows = area.get('objRow', [])
        if isinstance(rows, dict):
            rows = [rows]
        for row in rows:
            row_name = str(row.get('PhyRowId', '')).strip().upper()
            if not row_name:
                raise ValueError('District row label missing')
            entries = row.get('objSeat', [])
            if isinstance(entries, dict):
                entries = [entries]
            for seat in entries:
                # District uses 0 for available and 1 for unavailable.
                # Normalize to the shared BMS representation before comparison.
                raw_status = int(seat['SeatStatus'])
                status = {0: 1, 1: 2, 1000: 7, 1001: 8, 1002: 9}[raw_status]
                key = f'{area["AreaCode"]}:{row["GridRowId"]}:{seat["GridSeatNum"]}'
                number = seat.get('displaySeatNumber') or seat.get('seatNumber')
                if key in seats or number is None:
                    raise ValueError('District duplicate or incomplete seat')
                seats[key] = {'status': status, 'label': row_name + str(number), 'row': row_name}
    if len(seats) < 20:
        raise ValueError('District incomplete layout')
    return seats


def fetch_layout(row, day, post=None):
    cinema_id = int(row.get('district_cinema_id', 1022274))
    guest = f'{int(time.time() * 1000)}_{uuid.uuid4().int % 10**18}_{uuid.uuid4().hex}'
    post = post or Fetcher.post
    response = post(
        'https://api.edition.in/gw/consumer/movies/v1/select-seat',
        json={
            'cinemaId': cinema_id,
            'sessionId': row['session_id'],
            'fromdate': day,
            'freeSeating': False,
        },
        headers={
            'Origin': 'https://www.district.in',
            'Referer': 'https://www.district.in/',
            'paytmCinemaId': str(cinema_id),
            'x-guest-token': guest,
            'x-app-type': 'ed_web',
            'api_source': 'district',
        },
        timeout=20,
        retries=1,
    )
    if response.status != 200:
        raise SeatCheckError('response', 'district_http_rejected', response)
    try:
        payload = json.loads(response.body)
    except (ValueError, UnicodeError):
        raise SeatCheckError('decode', 'district_invalid_json', response) from None
    try:
        return parse_layout(payload)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SeatCheckError('layout', 'district_rejected_or_invalid_layout', response) from None


if __name__ == '__main__':
    from bms_district_bridge import enqueue_release
    from seat_monitor import ROOT

    workers = 4
    clients = [DeadlineClient() for _ in range(workers)]
    guards = SimpleQueue()
    for client in clients:
        guards.put(DistrictGuard(ROOT / 'runtime' / 'district-network.sqlite3', client))

    def fetch_parallel(row, day):
        guard = guards.get()
        try:
            return fetch_layout(
                row, day, post=lambda url, **kwargs: guard.request('post', url, **kwargs)
            )
        finally:
            guards.put(guard)

    try:
        main(
            prefix='district-seats',
            source_name='district.sqlite3',
            fetch_layout=fetch_parallel,
            poll_interval=20,
            on_release=enqueue_release,
            min_alert_seats=3,
            deliver_inline=False,
            fixed_initial=True,
            workers=workers,
        )
    finally:
        for client in clients:
            client.close()
