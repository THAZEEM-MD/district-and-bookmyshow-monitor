"""Fetch the public PVR Palazzo venue page with Scrapling and export listings."""

import argparse
import csv
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

from scrapling import Selector
from scrapling.fetchers import Fetcher

IST = timezone(timedelta(hours=5, minutes=30))
BASE = 'https://in.bookmyshow.com'
VENUE = 'PVR: Palazzo, The Nexus Vijaya Mall'


def booking_sessions(page, venue_code='PVPZ'):
    sessions = {}
    for script in page.css('script::text').getall():
        if not script.lstrip().startswith('window.__INITIAL_STATE__'):
            continue
        try:
            state = json.JSONDecoder().raw_decode(script.split('=', 1)[1].lstrip())[0]
        except (ValueError, IndexError):
            continue
        queries = state.get('venueShowtimesFunctionalApi', {}).get('queries', {})
        for query in queries.values():
            details = query.get('data', {}).get('showDetailsTransformed', {})
            if details.get('Venues', {}).get('VenueCode') != venue_code:
                continue
            for event in details.get('Event', []):
                for child in event.get('ChildEvents', []):
                    for show in child.get('ShowTimes', []):
                        key = (child.get('EventCode'), show.get('ShowTime'))
                        sessions.setdefault(key, []).append(show)
    return sessions


def extract(page, venue_code='PVPZ'):
    rows = []
    sessions = booking_sessions(page, venue_code)
    # Locate each movie through its link and nearest ancestor with booking buttons.
    # Avoid generated CSS class names, which can change between deployments.
    for anchor in page.css('a[href*="/movies/chennai/"]'):
        containers = anchor.xpath(
            'ancestor::*[.//*[@role="button" and starts-with(@aria-label,"Book ")]][1]'
        )
        if not containers:
            continue
        container = containers[0]
        title = anchor.get_all_text().strip()
        match = re.fullmatch(r'(.*?)\s+\(([^()]+)\)', title)
        language = container.css('a[href*="languages="]::text').get() or ''
        formats = container.xpath(
            './/a[contains(@href,"languages=")]/following-sibling::span/text()'
        ).getall()
        for button in container.css('[role="button"][aria-label^="Book "]'):
            time = button.attrib['aria-label'].removeprefix('Book ').strip()
            labels = [s.strip() for s in button.css('div[disabled]::text').getall() if s.strip()]
            rows.append(
                {
                    'movie': match[1] if match else title,
                    'certificate': match[2] if match else '',
                    'language': language,
                    'format': ' '.join(formats).strip(' ,'),
                    'showtime': time,
                    'labels': ', '.join(labels),
                    'availability_color': button.attrib.get('color', ''),
                    'movie_url': urljoin(BASE, anchor.attrib['href']),
                }
            )
            event_code = anchor.attrib['href'].rstrip('/').split('/')[-1]
            matches = sessions.get((event_code, time), [])
            if len(matches) == 1:
                show = matches[0]
                session_id = str(show.get('SessionId', ''))
                show_date = str(show.get('ShowDateCode', ''))
                if re.fullmatch(r'\d+', session_id) and re.fullmatch(r'\d{8}', show_date):
                    rows[-1].update(
                        session_id=session_id,
                        screen=show.get('ScreenName', ''),
                        booking_url=f'{BASE}/movies/chennai/seat-layout/{event_code}/{venue_code}/{session_id}/{show_date}',
                    )
            rows[-1].setdefault('session_id', '')
            rows[-1].setdefault('screen', '')
            rows[-1].setdefault('booking_url', '')
    embedded = []
    for script in page.css('script::text').getall():
        if not script.lstrip().startswith('window.__INITIAL_STATE__'):
            continue
        try:
            state = json.JSONDecoder().raw_decode(script.split('=', 1)[1].lstrip())[0]
        except (ValueError, IndexError):
            continue
        for query in state.get('venueShowtimesFunctionalApi', {}).get('queries', {}).values():
            details = query.get('data', {}).get('showDetailsTransformed', {})
            if details.get('Venues', {}).get('VenueCode') != venue_code:
                continue
            for event in details.get('Event', []):
                for child in event.get('ChildEvents', []):
                    code = child.get('EventCode', '')
                    for show in child.get('ShowTimes', []):
                        session = str(show.get('SessionId', ''))
                        day = str(show.get('ShowDateCode', ''))
                        if not re.fullmatch(r'\d+', session) or not re.fullmatch(r'\d{8}', day):
                            continue
                        if show.get('isShowtimeVisible') is False:
                            continue
                        title = (
                            event.get('EventTitle')
                            or child.get('EventName', '').rsplit(' - ', 1)[0]
                        )
                        dimension = child.get('EventDimension', '')
                        title = title.replace(f'({dimension})', '').strip()
                        embedded.append(
                            dict(
                                movie=title,
                                certificate=child.get('EventCensor', ''),
                                language=child.get('EventLanguage', ''),
                                format=dimension,
                                showtime=show.get('ShowTime', ''),
                                labels=show.get('SessionSubTitleAcronym', ''),
                                availability_color='',
                                session_id=session,
                                screen=show.get('ScreenName', ''),
                                movie_url=f'{BASE}/movies/chennai/{child.get("EventUrl", "")}/{code}',
                                booking_url=f'{BASE}/movies/chennai/seat-layout/{code}/{venue_code}/{session}/{day}',
                            )
                        )
    # Prefer session metadata where the DOM cannot distinguish same-time screens.
    structured_slots = {(r['movie_url'], r['showtime']) for r in embedded}
    rows = [
        r
        for r in rows
        if r['session_id'] or (r['movie_url'], r['showtime']) not in structured_slots
    ]
    seen = {r['session_id'] for r in rows if r['session_id']}
    for row in embedded:
        if row['session_id'] not in seen:
            rows.append(row)
            seen.add(row['session_id'])
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', default=datetime.now(IST).strftime('%Y-%m-%d'))
    parser.add_argument('--html', type=Path, help='Parse an already downloaded page offline')
    parser.add_argument('--output', type=Path, default=Path('data'))
    args = parser.parse_args()
    day = datetime.strptime(args.date, '%Y-%m-%d').date()
    url = f'{BASE}/cinemas/chennai/pvr-palazzo-the-nexus-vijaya-mall/buytickets/PVPZ/{day:%Y%m%d}'
    args.output.mkdir(parents=True, exist_ok=True)
    stem = args.output / f'palazzo_{day.isoformat()}'
    if args.html:
        page = Selector(args.html.read_bytes())
    else:
        page = Fetcher.get(url, timeout=40)
        stem.with_suffix('.html').write_bytes(page.body)
        if page.status != 200:
            raise SystemExit(
                f'HTTP {page.status}; saved response for inspection. No listings exported.'
            )
        if page.url.rstrip('/').split('/')[-1] != day.strftime('%Y%m%d'):
            raise SystemExit(
                f'Requested date unavailable: redirected to {page.url}. No listings exported.'
            )
    if VENUE not in page.get_all_text():
        raise SystemExit('Venue not found in response; no listings exported.')
    rows = extract(page)
    if not rows:
        raise SystemExit(
            'No showtimes found. Inspect the HTML: shows may be unavailable or markup may have changed.'
        )
    for row in rows:
        row.update(date=day.isoformat(), venue=VENUE, venue_code='PVPZ')
    payload = {
        'source_url': url,
        'extracted_at': datetime.now(IST).isoformat(),
        'input_mode': 'saved_html' if args.html else 'live',
        'note': 'Only shows present in this snapshot. Prices and seat counts are not extracted.',
        'showtimes': rows,
    }
    stem.with_suffix('.json').write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8'
    )
    with stem.with_suffix('.csv').open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f'Exported {len(rows)} showtimes to {stem}.json and .csv')
    for row in rows:
        print(f'{row["movie"]} | {row["language"]} | {row["format"]} | {row["showtime"]}')


if __name__ == '__main__':
    main()
